#!/data/projects/Jackalope/BaseMon/miniconda3/envs/ganon/bin/python
"""
Live Detection Module for GANON
Handles streaming waveform data and real-time template matching
"""

import json
import time
import numpy as np
from pathlib import Path
from datetime import datetime, timedelta, timezone
from collections import deque

from PyQt5 import QtCore, QtWidgets
from PyQt5.QtCore import QThread, pyqtSignal
from obspy import UTCDateTime
import pyqtgraph as pg

from scipy.signal import spectrogram, decimate
from skimage.feature import match_template
from skimage import measure

from template_bank import normalize_template
from template_matcher import run_template_bank, stack_correlation_maps
from detection_utils import detect_all_templates
from data_loader import load_ndc_data, NDC_AVAILABLE


EPOCH = datetime(1970, 1, 1, tzinfo=timezone.utc)


class LiveDetectionWorker(QThread):
    """Background thread for live streaming and detection"""

    # Signals
    new_detection = pyqtSignal(dict)  # Emits detection info
    new_spectrogram = pyqtSignal(np.ndarray, np.ndarray, np.ndarray, object)  # (sxx, times, freqs, start_time as datetime)
    new_correlation = pyqtSignal(dict, np.ndarray, np.ndarray, object)  # (responses dict, times, freqs, buffer_start_time as datetime)
    status_update = pyqtSignal(str)  # Status messages
    error_occurred = pyqtSignal(str)  # Error messages
    countdown_update = pyqtSignal(float, float)  # (remaining_seconds, interval_seconds)

    def __init__(self, config):
        """
        Initialize live detection worker

        Args:
            config: Dictionary containing:
                - connection_string: Database connection string
                - css_table: CSS table name (e.g., 'wfdisc')
                - station: Station code
                - channel: Channel code
                - template_bank: Dictionary of templates
                - detection_config: Detection parameters (thresholds, etc.)
                - window_duration: Total window duration in seconds (default: 60)
                - new_data_length: Length of new data to fetch each cycle (default: 5)
                - update_interval: Seconds between updates (default: 5)
                - spectrogram_params: Dict with nperseg, noverlap, etc.
        """
        super().__init__()

        self.config = config
        self.is_running = False
        self.is_paused = False

        # Extract configuration
        self.connection_string = config['connection_string']
        self.css_table = config['css_table']
        self.station = config['station']
        self.channel = config['channel']
        self.template_bank = config['template_bank']

        # Extract and validate detection configuration with all parameters
        det_config = config.get('detection_config', {})
        self.detection_config = {
            # Core detection parameters
            'chunk_duration': det_config.get('chunk_duration', 0.0),
            'high_mode': det_config.get('high_mode', 'percentile'),
            'high_value': det_config.get('high_value', 99.5),
            'low_mode': det_config.get('low_mode', 'percentile'),
            'low_value': det_config.get('low_value', 98.0),
            'max_detections': det_config.get('max_detections', 50),

            # Harmonic filtering parameters
            'harmonics_allowed': det_config.get('harmonics_allowed', ''),
            'harmonic_requirement': det_config.get('harmonic_requirement', 2),

            # Consecutive chunk requirement
            'min_consecutive_chunks': det_config.get('min_consecutive_chunks', 1),

            # Gap rejection parameters
            'reject_gaps': det_config.get('reject_gaps', False),
            'gap_threshold': det_config.get('gap_threshold', 0.001),

            # Peak detection parameters (for future implementation)
            'enable_peak_detection': det_config.get('enable_peak_detection', False),
            'peak_threshold': det_config.get('peak_threshold', 0.5),
            'peak_consecutive_slices': det_config.get('peak_consecutive_slices', 5),
        }

        # Log configuration
        print(f"[LIVE] Detection config loaded:")
        print(f"  Chunk duration: {self.detection_config['chunk_duration']}s")
        print(f"  Thresholds: {self.detection_config['high_mode']}={self.detection_config['high_value']} / "
              f"{self.detection_config['low_mode']}={self.detection_config['low_value']}")
        print(f"  Harmonic requirement: {self.detection_config['harmonic_requirement']} bands")
        print(f"  Min consecutive chunks: {self.detection_config['min_consecutive_chunks']}")
        print(f"  Gap rejection: {self.detection_config['reject_gaps']} (threshold={self.detection_config['gap_threshold']})")
        if self.detection_config['harmonics_allowed']:
            print(f"  Harmonics allowed: {self.detection_config['harmonics_allowed'][:80]}...")

        # Streaming parameters
        self.window_duration = config.get('window_duration', 60)  # Total window size (seconds)
        self.new_data_length = config.get('new_data_length', 5)  # New data each cycle (seconds)
        self.update_interval = config.get('update_interval', 5)  # Time between updates (seconds)

        # Spectrogram parameters
        spec_params = config.get('spectrogram_params', {})
        self.decimation_factor = spec_params.get('decimation', 1)

        # Parse window and overlap from new format
        window_seconds = spec_params.get('window_seconds', 0.25)
        overlap_percent = spec_params.get('overlap_percent', 90.0)

        # Calculate nperseg and noverlap (will be finalized after we know sample rate)
        self.window_seconds = window_seconds
        self.overlap_percent = overlap_percent
        self.nperseg = None  # Will be set after decimation
        self.noverlap = None  # Will be set after decimation

        # Whitening options
        self.vertical_whiten = spec_params.get('vertical_whiten', False)
        self.horizontal_whiten = spec_params.get('horizontal_whiten', False)

        # Spectrogram display history
        self.display_duration = config.get('display_duration', 600)  # Display window (seconds) - default 10 min
        self.spectrogram_history = []  # List of dicts: {'sxx', 'times', 'start_time', 'end_time'}

        # Detection window (60 seconds: new data + previous 55 seconds)
        self.detection_window_duration = 60.0  # seconds

        # Track timestamps for data fetching
        self.last_fetched_end_time = None  # Tracks the end of last successfully fetched data
        self.sample_rate = None

        # Waveform data buffer for detection (keep 60 seconds for detection window)
        self.detection_buffer = deque(maxlen=None)  # Will set maxlen after first fetch

        # Track last detection time to avoid duplicates
        self.last_detection_time = None

    def run(self):
        """Main streaming loop"""
        self.is_running = True
        self.status_update.emit("Starting live streaming...")

        if not NDC_AVAILABLE:
            self.error_occurred.emit("NDC support not available. Cannot stream from database.")
            return

        try:
            # Initialize with historical data for display (10 minutes ago to ~2 min ago due to delay)
            self._initialize_historical_display()

            while self.is_running:
                if self.is_paused:
                    time.sleep(0.5)
                    continue

                cycle_start = time.time()

                # Try to fetch new data from database
                # Query from last_fetched_end_time to now (accounting for ~2 min delay)
                new_data_chunk = self._fetch_next_chunk()

                if new_data_chunk is not None:
                    # Unpack chunk info
                    waveform, chunk_start_time, chunk_sample_rate = new_data_chunk

                    # Add new waveform data to display buffer (old data drops off)
                    old_buffer_size = len(self.display_waveform_buffer)
                    self.display_waveform_buffer.extend(waveform)
                    new_buffer_size = len(self.display_waveform_buffer)

                    # Log buffer status
                    buffer_duration = new_buffer_size / chunk_sample_rate
                    self.status_update.emit(f"Buffer: {old_buffer_size} → {new_buffer_size} samples ({buffer_duration:.1f}s)")

                    # Update buffer start time (shifts forward as old data drops)
                    samples_added = len(waveform)
                    time_shift = samples_added / chunk_sample_rate
                    self.display_buffer_start_time = self.display_buffer_start_time + timedelta(seconds=time_shift)

                    # Recompute spectrogram from FULL continuous buffer (Beholder approach)
                    # This ensures consistent amplitudes across the entire display
                    new_sxx, new_times, freqs = self._create_spectrogram_from_buffer(
                        self.display_waveform_buffer,
                        self.display_buffer_start_time,
                        chunk_sample_rate
                    )

                    if new_sxx is not None:
                        # Store current spectrogram
                        self.current_spectrogram = new_sxx
                        self.current_spec_times = new_times
                        self.current_spec_freqs = freqs

                        # Emit for visualization
                        try:
                            self.status_update.emit(f"Display: {self.display_buffer_start_time.strftime('%H:%M:%S')} ({new_sxx.shape[1]} time bins)")
                            self.new_spectrogram.emit(new_sxx, new_times, freqs, self.display_buffer_start_time)
                        except Exception as e:
                            self.error_occurred.emit(f"Failed to emit spectrogram: {e}")
                            import traceback
                            traceback.print_exc()

                        # Update detection buffer for detection (keep rolling 60 seconds)
                        self._update_detection_buffer(waveform, chunk_sample_rate)

                        # Run detection on the detection window (60 seconds)
                        detections = self._run_detection_on_buffer(freqs)

                        # Emit detections
                        for det in detections:
                            self.new_detection.emit(det)
                else:
                    self.status_update.emit("No new data available yet (database delay ~2 min)")

                # Wait for next update interval
                elapsed = time.time() - cycle_start
                sleep_time = max(0.1, self.update_interval - elapsed)

                # Countdown timer
                countdown_start = time.time()
                while (time.time() - countdown_start) < sleep_time and self.is_running and not self.is_paused:
                    remaining = sleep_time - (time.time() - countdown_start)
                    self.countdown_update.emit(remaining, self.update_interval)
                    time.sleep(0.1)

        except Exception as e:
            import traceback
            self.error_occurred.emit(f"Streaming error: {e}\n{traceback.format_exc()}")
        finally:
            self.is_running = False
            self.status_update.emit("Streaming stopped")

    def _initialize_historical_display(self):
        """
        Initialize by loading historical data for display (10 minutes)
        Accounts for ~2 minute database delay
        """
        self.status_update.emit("Loading historical data for display...")

        # Load from (10 + 2) minutes ago to 2 minutes ago (accounting for delay)
        now = datetime.now(timezone.utc)
        data_delay = timedelta(minutes=2)
        query_end_time = now - data_delay
        query_start_time = query_end_time - timedelta(seconds=self.display_duration)

        start_str = query_start_time.strftime("%Y-%m-%d %H:%M:%S")
        self.status_update.emit(f"Fetching {self.display_duration}s from {start_str}")

        # Load historical data
        data, fs, start_dt, duration = load_ndc_data(
            self.connection_string,
            self.css_table,
            self.station,
            self.channel,
            start_str,
            self.display_duration
        )

        if data is None:
            raise RuntimeError(f"Failed to load historical data for {self.station}.{self.channel}")

        # Decimate if needed
        if self.decimation_factor > 1:
            data = decimate(data, self.decimation_factor, ftype='fir', zero_phase=True)
            fs = fs / self.decimation_factor

    def _initialize_historical_display(self):
        """
        Initialize by loading historical data for display (10 minutes)
        Accounts for ~2 minute database delay
        """
        self.status_update.emit("Loading historical data for display...")

        # Load from (10 + 2) minutes ago to 2 minutes ago (accounting for delay)
        now = datetime.now(timezone.utc)
        data_delay = timedelta(minutes=2)
        query_end_time = now - data_delay
        query_start_time = query_end_time - timedelta(seconds=self.display_duration)

        start_str = query_start_time.strftime("%Y-%m-%d %H:%M:%S")
        self.status_update.emit(f"Fetching {self.display_duration}s from {start_str}")

        # Load historical data
        data, fs, start_dt, duration = load_ndc_data(
            self.connection_string,
            self.css_table,
            self.station,
            self.channel,
            start_str,
            self.display_duration
        )

        if data is None:
            raise RuntimeError(f"Failed to load historical data for {self.station}.{self.channel}")

        # Decimate if needed
        if self.decimation_factor > 1:
            data = decimate(data, self.decimation_factor, ftype='fir', zero_phase=True)
            fs = fs / self.decimation_factor

        self.sample_rate = fs

        # Calculate nperseg and noverlap based on sample rate
        self.nperseg = max(8, int(round(self.window_seconds * self.sample_rate)))
        self.noverlap = int(round(self.nperseg * self.overlap_percent / 100.0))
        self.noverlap = min(self.noverlap, self.nperseg - 1)

        print(f"Spectrogram parameters: nperseg={self.nperseg}, noverlap={self.noverlap} ({self.overlap_percent}%)")
        print(f"Whitening: vertical={self.vertical_whiten}, horizontal={self.horizontal_whiten}")

        # Initialize the continuous waveform buffer for spectrogram display
        # Keep the full display_duration worth of data
        display_buffer_samples = int(fs * self.display_duration)
        self.display_waveform_buffer = deque(data, maxlen=display_buffer_samples)
        self.display_buffer_start_time = start_dt

        # Create initial spectrogram from full buffer
        hist_sxx, hist_times, freqs = self._create_spectrogram_from_buffer(
            self.display_waveform_buffer,
            self.display_buffer_start_time,
            fs
        )

        if hist_sxx is not None:
            # Store the initial spectrogram
            self.current_spectrogram = hist_sxx
            self.current_spec_times = hist_times
            self.current_spec_freqs = freqs

        # Initialize detection buffer (keep last 60 seconds for detection)
        detection_buffer_samples = int(self.sample_rate * self.detection_window_duration)
        self.detection_buffer = deque(data[-detection_buffer_samples:], maxlen=detection_buffer_samples)

        # Track where we left off (end of historical data)
        self.last_fetched_end_time = start_dt + timedelta(seconds=duration)

        self.status_update.emit(f"Initialized with {len(self.display_waveform_buffer)} samples")
        self.status_update.emit(f"Last fetched time: {self.last_fetched_end_time.strftime('%H:%M:%S')}")

    def _fetch_next_chunk(self):
        """
        Fetch next chunk of new data from database
        Returns: (waveform, chunk_start_time, sample_rate) or None if no new data available
        """
        # Query from last_fetched_end_time to new_data_length seconds later
        query_start_time = self.last_fetched_end_time
        query_duration = self.new_data_length

        start_str = query_start_time.strftime("%Y-%m-%d %H:%M:%S")

        self.status_update.emit(f"Querying for {query_duration}s from {start_str}...")

        # Try to load new data
        data, fs, start_dt, duration = load_ndc_data(
            self.connection_string,
            self.css_table,
            self.station,
            self.channel,
            start_str,
            query_duration
        )

        if data is None or len(data) == 0:
            # No new data available yet
            return None

        # Decimate if needed
        if self.decimation_factor > 1:
            data = decimate(data, self.decimation_factor, ftype='fir', zero_phase=True)
            fs = fs / self.decimation_factor

        # Update last fetched time
        self.last_fetched_end_time = start_dt + timedelta(seconds=duration)

        self.status_update.emit(f"Fetched {len(data)} samples ({duration:.1f}s)")

        return (data, start_dt, fs)

    def _update_detection_buffer(self, new_waveform, sample_rate):
        """Add new waveform data to detection buffer (keeps rolling 60 seconds)"""
        self.detection_buffer.extend(new_waveform)

    def _create_spectrogram_from_buffer(self, waveform_buffer, buffer_start_time, sample_rate):
        """
        Create spectrogram from the full continuous waveform buffer
        This matches Beholder's approach - always compute on the full window for consistent amplitudes
        """
        try:
            # Convert deque to array
            buffer_array = np.array(waveform_buffer)

            if len(buffer_array) < self.nperseg:
                self.status_update.emit("Buffer too small for spectrogram")
                return None, None, None

            # Compute spectrogram on FULL buffer
            freqs, times, sxx = spectrogram(
                buffer_array,
                fs=sample_rate,
                window='hann',
                nperseg=self.nperseg,
                noverlap=self.noverlap,
                nfft=self.nperseg,
                detrend=False,
                scaling='density',
                mode='psd'
            )

            # Convert to dB
            sxx = np.maximum(sxx, np.finfo(float).tiny)
            sxx_db = 10.0 * np.log10(sxx)

            # Apply whitening if enabled
            if self.horizontal_whiten:
                # Subtract row-wise median (time whitening)
                row_medians = np.median(sxx_db, axis=1, keepdims=True)
                sxx_db = sxx_db - row_medians

            if self.vertical_whiten:
                # Subtract column-wise median (frequency whitening)
                col_medians = np.median(sxx_db, axis=0, keepdims=True)
                sxx_db = sxx_db - col_medians

            return sxx_db, times, freqs

        except Exception as e:
            self.error_occurred.emit(f"Spectrogram creation failed: {e}")
            return None, None, None

    def _create_spectrogram_chunk(self, waveform_data, chunk_start_time, sample_rate):
        """Create spectrogram from a waveform chunk (DEPRECATED - use _create_spectrogram_from_buffer instead)"""
        try:
            if len(waveform_data) < self.nperseg:
                self.status_update.emit("Chunk too small for spectrogram")
                return None, None, None

            # Compute spectrogram
            freqs, times, sxx = spectrogram(
                waveform_data,
                fs=sample_rate,
                window='hann',
                nperseg=self.nperseg,
                noverlap=self.noverlap,
                nfft=self.nperseg,
                detrend=False,
                scaling='density',
                mode='psd'
            )

            # Convert to dB
            sxx = np.maximum(sxx, np.finfo(float).tiny)
            sxx_db = 10.0 * np.log10(sxx)

            # Apply whitening if enabled (same as display spectrogram)
            if self.horizontal_whiten:
                # Subtract row-wise median (time whitening)
                row_medians = np.median(sxx_db, axis=1, keepdims=True)
                sxx_db = sxx_db - row_medians

            if self.vertical_whiten:
                # Subtract column-wise median (frequency whitening)
                col_medians = np.median(sxx_db, axis=0, keepdims=True)
                sxx_db = sxx_db - col_medians

            return sxx_db, times, freqs

        except Exception as e:
            self.error_occurred.emit(f"Spectrogram creation failed: {e}")
            return None, None, None

    def _add_spectrogram_to_history(self, sxx_db, times, chunk_start_time):
        """Add a new spectrogram chunk to history"""
        end_time = chunk_start_time + timedelta(seconds=float(times[-1]))

        self.spectrogram_history.append({
            'sxx': sxx_db,
            'times': times,  # Relative times within this chunk
            'start_time': chunk_start_time,
            'end_time': end_time
        })

        # Prune old spectrograms outside display window
        if len(self.spectrogram_history) > 0:
            latest_time = self.spectrogram_history[-1]['end_time']
            cutoff_time = latest_time - timedelta(seconds=self.display_duration)

            self.spectrogram_history = [
                item for item in self.spectrogram_history
                if item['end_time'] > cutoff_time
            ]

    def _build_composite_display(self):
        """
        Build composite spectrogram from history chunks

        Returns:
            composite_sxx: Concatenated spectrogram
            composite_times: Time array (relative to earliest_time)
            earliest_time: Start time of composite display
        """
        if len(self.spectrogram_history) == 0:
            return None, None, None

        # If only one chunk, return it directly
        if len(self.spectrogram_history) == 1:
            item = self.spectrogram_history[0]
            return item['sxx'], item['times'], item['start_time']

        # Build composite by concatenating horizontally
        earliest_time = self.spectrogram_history[0]['start_time']
        composite_chunks = []
        composite_time_chunks = []

        for item in self.spectrogram_history:
            # Time offset from earliest_time
            time_offset = (item['start_time'] - earliest_time).total_seconds()

            # Adjust times to be relative to earliest_time
            adjusted_times = item['times'] + time_offset

            composite_chunks.append(item['sxx'])
            composite_time_chunks.append(adjusted_times)

        # Concatenate all spectrograms horizontally (along time axis = axis 1)
        composite_sxx = np.concatenate(composite_chunks, axis=1)
        composite_times = np.concatenate(composite_time_chunks)

        return composite_sxx, composite_times, earliest_time

    def _run_detection_on_buffer(self, freqs):
        """
        Run detection on the 60-second detection buffer
        Uses chunked detection from config
        """
        detections_list = []

        try:
            # Get detection buffer as array
            buffer_array = np.array(self.detection_buffer)

            if len(buffer_array) < self.nperseg:
                return []

            # Create spectrogram from detection buffer
            det_sxx_db, det_times, det_freqs = self._create_spectrogram_chunk(
                buffer_array,
                None,  # Start time not needed for detection
                self.sample_rate
            )

            if det_sxx_db is None:
                return []

            # Run template bank
            responses = run_template_bank(det_sxx_db, self.template_bank)

            # Get chunk duration from detection config
            chunk_duration = self.detection_config.get('chunk_duration', 0.0)

            if chunk_duration > 0:
                # Chunked detection (like GANON does)
                detections = self._run_chunked_detection(
                    responses,
                    det_times,
                    det_freqs,
                    chunk_duration
                )
            else:
                # Single-shot detection
                det_config = self.detection_config
                detections, _ = detect_all_templates(
                    responses=responses,
                    high_mode=det_config.get('high_mode', 'percentile'),
                    high_value=det_config.get('high_value', 99.5),
                    low_mode=det_config.get('low_mode', 'percentile'),
                    low_value=det_config.get('low_value', 98.0),
                    max_detections_per_template=det_config.get('max_detections', 50)
                )

            # Apply additional filtering
            detections = self._apply_detection_filters(detections, det_sxx_db, det_times, det_freqs, self.detection_config)

            # Calculate absolute time offset for correlation display
            # Detection buffer ends at last_fetched_end_time
            buffer_duration = len(buffer_array) / self.sample_rate
            buffer_start_time = self.last_fetched_end_time - timedelta(seconds=buffer_duration)

            # Emit correlation matrices for visualization with buffer start time
            self.new_correlation.emit(responses, det_times, det_freqs, buffer_start_time)

            # Convert detections to output format with absolute times
            # Calculate absolute time offset (detection buffer ends at last_fetched_end_time)
            buffer_duration = len(buffer_array) / self.sample_rate
            buffer_start_time = self.last_fetched_end_time - timedelta(seconds=buffer_duration)

            for det in detections:
                # Get detection time relative to buffer
                det_time_rel = det_times[det.peak_col] if det.peak_col < len(det_times) else det_times[-1]
                abs_time = buffer_start_time + timedelta(seconds=float(det_time_rel))

                # Skip if too close to last detection (avoid duplicates)
                if self.last_detection_time and abs(abs_time.timestamp() - self.last_detection_time) < 1.0:
                    continue

                self.last_detection_time = abs_time.timestamp()

                # Get frequency range
                f_min = det_freqs[det.bbox_rows[0]] if det.bbox_rows[0] < len(det_freqs) else det_freqs[0]
                f_max = det_freqs[det.bbox_rows[1]] if det.bbox_rows[1] < len(det_freqs) else det_freqs[-1]
                f_center = (f_min + f_max) / 2.0

                # Get detection label if set by filters
                det_label = getattr(det, 'detection_label', det.template_name)
                det_color = getattr(det, 'detection_color', '#ff0000')

                # Get band metrics if available
                band_idx = getattr(det, 'band_idx', -1)
                band_name = getattr(det, 'band_name', 'Unknown')
                band_frequency_range = getattr(det, 'band_frequency_range', None)
                bands_matched = getattr(det, 'bands_matched', [])
                band_count = getattr(det, 'band_count', 0)
                correlation_per_band = getattr(det, 'correlation_per_band', {})
                band_coverage_pct = getattr(det, 'band_coverage_pct', 0.0)
                consecutive_status = getattr(det, 'consecutive_status', 'N/A')

                # Build detection dict with enhanced metrics
                det_dict = {
                    'station': self.station,
                    'channel': self.channel,
                    'time': abs_time.isoformat(),
                    'time_offset': det_time_rel,  # For plotting on display
                    'template_name': det.template_name,
                    'detection_label': det_label,
                    'detection_color': det_color,
                    'peak_value': float(det.peak_value),
                    'freq_min': float(f_min),
                    'freq_max': float(f_max),
                    'freq_center': float(f_center),
                    'duration': float(det_times[det.bbox_cols[1]] - det_times[det.bbox_cols[0]]) if det.bbox_cols[1] < len(det_times) else 0.0,
                    # Band metrics
                    'band_idx': band_idx,
                    'band_name': band_name,
                    'band_frequency_range': band_frequency_range,
                    'bands_matched': bands_matched,
                    'band_count': band_count,
                    'correlation_per_band': correlation_per_band,
                    'band_coverage_pct': band_coverage_pct,
                    'consecutive_status': consecutive_status,
                    # Include bbox for plotting
                    'bbox_rows': det.bbox_rows,
                    'bbox_cols': det.bbox_cols,
                    'region_mask': det.region_mask
                }

                detections_list.append(det_dict)

                # Enhanced console output
                print(f"\n{'='*60}")
                print(f"DETECTION: {det_label} at {abs_time.strftime('%H:%M:%S')}")
                print(f"  Frequency: {f_min:.1f}-{f_max:.1f} Hz (center: {f_center:.1f} Hz)")
                print(f"  Correlation: {det.peak_value:.3f}")

                if band_count > 0:
                    # Get harmonic config to show total bands
                    harmonic_config = self._parse_harmonic_ranges(self.detection_config.get('harmonics_allowed', ''))
                    total_bands = len(harmonic_config['ranges']) if harmonic_config else 0

                    print(f"  Band Coverage: {band_count}/{total_bands} bands ({band_coverage_pct:.1f}%)")
                    print(f"  This detection: {band_name} ({band_frequency_range[0]:.0f}-{band_frequency_range[1]:.0f} Hz)" if band_frequency_range else "")
                    print(f"  Bands matched in chunk: {[i+1 for i in sorted(bands_matched)]}")
                    print(f"  Correlation per band:")
                    for bid in sorted(correlation_per_band.keys()):
                        corr = correlation_per_band[bid]
                        if harmonic_config:
                            band_range = harmonic_config['ranges'][bid]
                            print(f"    Band {bid+1} ({band_range[0]:.0f}-{band_range[1]:.0f} Hz): {corr:.3f}")

                print(f"  Consecutive: {consecutive_status}")
                print(f"{'='*60}\n")

                # Also emit short status update for GUI
                self.status_update.emit(
                    f"DETECTION: {det_label} at {abs_time.strftime('%H:%M:%S')} | "
                    f"{f_min:.1f}-{f_max:.1f} Hz | corr={det.peak_value:.3f} | "
                    f"bands={band_count}"
                )

        except Exception as e:
            self.error_occurred.emit(f"Detection failed: {e}")
            import traceback
            traceback.print_exc()

        return detections_list

    def _run_chunked_detection(self, responses, times, freqs, chunk_duration):
        """
        Run detection in time chunks (similar to GANON's chunked detection)

        Args:
            responses: Dict of correlation matrices {template_name: corr_matrix}
            times: Time array for correlation matrices
            freqs: Frequency array for correlation matrices
            chunk_duration: Duration of each chunk in seconds

        Returns:
            List of Detection objects that pass all filtering criteria
        """
        import time as time_module

        # Calculate chunks based on time axis
        total_duration = times[-1] - times[0]
        num_chunks = int(np.ceil(total_duration / chunk_duration))

        # Track chunks and detections
        chunks_with_detections = []  # List of (chunk_idx, has_detections)
        all_chunk_detections = []   # List of (chunk_idx, detection)

        print(f"[LIVE] Processing {num_chunks} chunks of {chunk_duration}s each")

        for chunk_idx in range(num_chunks):
            chunk_start_time = times[0] + chunk_idx * chunk_duration
            chunk_end_time = min(chunk_start_time + chunk_duration, times[-1])

            # Find column indices for this time chunk
            col_start = np.searchsorted(times, chunk_start_time)
            col_end = np.searchsorted(times, chunk_end_time)

            # Create chunk responses (slice correlation matrices)
            chunk_responses = {}
            for name, corr_matrix in responses.items():
                chunk_responses[name] = corr_matrix[:, col_start:col_end]

            t0 = time_module.time()

            # Run detections on this chunk
            det_config = self.detection_config
            chunk_detections, _ = detect_all_templates(
                responses=chunk_responses,
                high_mode=det_config.get('high_mode', 'percentile'),
                high_value=det_config.get('high_value', 99.5),
                low_mode=det_config.get('low_mode', 'percentile'),
                low_value=det_config.get('low_value', 98.0),
                max_detections_per_template=det_config.get('max_detections', 50)
            )

            # Offset detection columns to match full matrix
            for det in chunk_detections:
                det.peak_col += col_start
                det.bbox_cols = (det.bbox_cols[0] + col_start, det.bbox_cols[1] + col_start)

            elapsed = time_module.time() - t0

            # Filter this chunk
            filtered_detections = self._filter_chunk_by_harmonics(
                chunk_detections,
                freqs,
                times,
                chunk_idx,
                num_chunks
            )

            has_detections = len(filtered_detections) > 0
            chunks_with_detections.append((chunk_idx, has_detections))

            # Store detections with their chunk index
            for det in filtered_detections:
                all_chunk_detections.append((chunk_idx, det))

            print(f"  [Chunk {chunk_idx+1}/{num_chunks}] t=[{chunk_start_time:.1f}, {chunk_end_time:.1f}]s: "
                  f"{len(chunk_detections)} initial → {len(filtered_detections)} passed ({elapsed:.3f}s)")

        # Apply consecutive chunk requirement
        min_consecutive = self.detection_config.get('min_consecutive_chunks', 1)
        valid_detections = self._filter_by_consecutive_chunks(
            all_chunk_detections,
            chunks_with_detections,
            min_consecutive
        )

        # Sort by peak value
        valid_detections.sort(key=lambda d: d.peak_value, reverse=True)

        print(f"[LIVE] Total: {len(all_chunk_detections)} detections → "
              f"{len(valid_detections)} after consecutive requirement (min={min_consecutive})")

        return valid_detections

    def _filter_chunk_by_harmonics(self, chunk_detections, freqs, times, chunk_idx, num_chunks):
        """
        Filter a chunk's detections based on harmonic frequency requirements and data gaps
        Enhanced version with band-level metrics tracking

        Args:
            chunk_detections: List of Detection objects from this chunk
            freqs: Frequency array
            times: Time array
            chunk_idx: Current chunk index
            num_chunks: Total number of chunks

        Returns:
            List of filtered detections with band metrics attached
        """
        harmonic_config = self._parse_harmonic_ranges(self.detection_config.get('harmonics_allowed', ''))
        reject_gaps = self.detection_config.get('reject_gaps', False)
        gap_threshold = self.detection_config.get('gap_threshold', 0.001)

        # If no filtering enabled at all, return all detections
        if harmonic_config is None and not reject_gaps:
            return chunk_detections

        harmonic_requirement = self.detection_config.get('harmonic_requirement', 2)

        # Extract ranges from config
        harmonic_ranges = harmonic_config['ranges'] if harmonic_config else None
        detection_name = harmonic_config['name'] if harmonic_config else 'detection'
        detection_color = harmonic_config['color'] if harmonic_config else '#ff0000'

        # Track band assignments and correlations for metrics
        band_assignments = {}  # det_idx -> band_idx
        band_correlations = {}  # band_idx -> max_correlation

        # Filter detections
        detections_passed = []
        det_idx = 0

        for det in chunk_detections:
            # Get frequency of this detection
            freq = float(freqs[det.peak_row]) if det.peak_row < len(freqs) else 0.0

            # Check harmonic range if enabled
            if harmonic_ranges is not None:
                in_range = False
                matched_band_idx = -1

                for band_idx, (f_min, f_max) in enumerate(harmonic_ranges):
                    if f_min <= freq <= f_max:
                        in_range = True
                        matched_band_idx = band_idx
                        break

                if not in_range:
                    continue  # Skip out-of-range detections

                # Track band assignment
                band_assignments[det_idx] = matched_band_idx

                # Track max correlation per band
                if matched_band_idx not in band_correlations:
                    band_correlations[matched_band_idx] = det.peak_value
                else:
                    band_correlations[matched_band_idx] = max(
                        band_correlations[matched_band_idx],
                        det.peak_value
                    )

            # Check for data gap if enabled
            if reject_gaps and hasattr(self, 'detection_buffer'):
                if det.bbox_cols[0] < len(times) and det.bbox_cols[1] < len(times):
                    t_start = times[det.bbox_cols[0]]
                    t_end = times[det.bbox_cols[1]]

                    # Convert to signal sample indices
                    start_sample = int(t_start * self.sample_rate)
                    end_sample = int(t_end * self.sample_rate)

                    # Get buffer as array
                    buffer_array = np.array(self.detection_buffer)

                    # Clamp to buffer bounds
                    start_sample = max(0, min(start_sample, len(buffer_array) - 1))
                    end_sample = max(0, min(end_sample, len(buffer_array)))

                    if end_sample > start_sample:
                        # Check if signal is near zero (gap)
                        signal_segment = buffer_array[start_sample:end_sample]

                        # Count actual zeros
                        zero_count = np.sum(signal_segment == 0.0)
                        zero_fraction = zero_count / len(signal_segment)

                        # Detailed gap check output
                        print(f"    Gap check [det {det_idx}]: t=[{t_start:.1f}, {t_end:.1f}]s, "
                              f"samples={len(signal_segment)}, zeros={zero_count} ({zero_fraction*100:.1f}%), "
                              f"threshold={gap_threshold*100:.1f}%")

                        if zero_fraction > gap_threshold:
                            print(f"      → REJECTED (gap detected)")
                            continue

            # Passed all checks - store detection name and color
            det.detection_label = detection_name
            det.detection_color = detection_color

            # Attach band metrics to detection
            if matched_band_idx >= 0:
                det.band_idx = matched_band_idx
                det.band_name = f"Band {matched_band_idx + 1}"
                if harmonic_ranges:
                    det.band_frequency_range = harmonic_ranges[matched_band_idx]

            detections_passed.append(det)
            det_idx += 1

        # Check if we meet the harmonic requirement (only if harmonic ranges are set)
        if harmonic_ranges is not None:
            # Count how many DIFFERENT frequency bands have detections
            bands_with_detections = set(band_assignments.values())

            # Need detections in at least N different bands
            if len(bands_with_detections) >= harmonic_requirement:
                print(f"    → Chunk PASSED: {detection_name} "
                      f"({len(detections_passed)} detections in {len(bands_with_detections)} bands)")
                print(f"      Bands matched: {sorted(bands_with_detections)}")
                for band_idx in sorted(bands_with_detections):
                    band_range = harmonic_ranges[band_idx]
                    corr = band_correlations.get(band_idx, 0.0)
                    print(f"        Band {band_idx+1} ({band_range[0]:.0f}-{band_range[1]:.0f} Hz): corr={corr:.3f}")

                # Attach overall metrics to each detection in this chunk
                for det in detections_passed:
                    det.bands_matched = list(bands_with_detections)
                    det.band_count = len(bands_with_detections)
                    det.correlation_per_band = dict(band_correlations)
                    det.band_coverage_pct = (len(bands_with_detections) / len(harmonic_ranges) * 100) if harmonic_ranges else 0.0

                return detections_passed
            else:
                # Requirement not met (not enough different bands)
                print(f"    → Chunk REJECTED: only {len(bands_with_detections)} bands have detections "
                      f"(need {harmonic_requirement})")
                return []
        else:
            # No harmonic requirement, just return what passed gap filtering
            return detections_passed

    def _filter_by_consecutive_chunks(self, all_chunk_detections, chunks_with_detections, min_consecutive):
        """
        Filter detections to only keep those from consecutive runs of valid chunks

        Args:
            all_chunk_detections: List of (chunk_idx, detection) tuples
            chunks_with_detections: List of (chunk_idx, has_detections) tuples
            min_consecutive: Minimum consecutive chunks required

        Returns:
            List of Detection objects from valid consecutive runs
        """
        if min_consecutive <= 1:
            # No consecutive requirement, return all detections
            return [det for _, det in all_chunk_detections]

        # Find consecutive runs of chunks with detections
        consecutive_runs = []
        current_run = []

        for chunk_idx, has_detections in chunks_with_detections:
            if has_detections:
                current_run.append(chunk_idx)
            else:
                if len(current_run) >= min_consecutive:
                    consecutive_runs.append(current_run)
                current_run = []

        # Don't forget the last run
        if len(current_run) >= min_consecutive:
            consecutive_runs.append(current_run)

        # Flatten to get all valid chunk indices
        valid_chunk_indices = set()
        for run in consecutive_runs:
            valid_chunk_indices.update(run)

        print(f"  Consecutive filtering: found {len(consecutive_runs)} runs meeting requirement (min={min_consecutive})")
        print(f"  Valid chunks: {sorted(valid_chunk_indices)}")

        # Filter detections to only those from valid chunks
        filtered_detections = []
        for chunk_idx, det in all_chunk_detections:
            if chunk_idx in valid_chunk_indices:
                # Attach consecutive status to detection
                det.consecutive_status = f"Part of {len(consecutive_runs)} valid run(s)"
                filtered_detections.append(det)

        return filtered_detections

    def _run_detection(self, sxx_db, times, freqs):
        """Run template matching and detection on spectrogram (OLD METHOD - DEPRECATED)"""
        detections_list = []

        try:
            # Run template bank
            responses = run_template_bank(sxx_db, self.template_bank)

            # Run detections
            det_config = self.detection_config
            detections, details = detect_all_templates(
                responses=responses,
                high_mode=det_config.get('high_mode', 'percentile'),
                high_value=det_config.get('high_value', 99.5),
                low_mode=det_config.get('low_mode', 'percentile'),
                low_value=det_config.get('low_value', 98.0),
                max_detections_per_template=det_config.get('max_detections', 50)
            )

            # Apply additional filtering from detection config
            detections = self._apply_detection_filters(detections, sxx_db, times, freqs, det_config)

            # Filter detections in the "new data" region
            # Only report detections in the newest portion of the window
            new_data_time_threshold = (self.window_duration - self.new_data_length)

            for det in detections:
                # Get detection time
                det_time = times[det.peak_col] if det.peak_col < len(times) else times[-1]

                # Only report if in new data region
                if det_time >= new_data_time_threshold:
                    # Calculate absolute time
                    abs_time = self.buffer_start_time + timedelta(seconds=float(det_time))

                    # Avoid duplicate detections
                    if self.last_detection_time and abs(abs_time.timestamp() - self.last_detection_time) < 1.0:
                        continue  # Skip if within 1 second of last detection

                    self.last_detection_time = abs_time.timestamp()

                    # Get frequency range
                    f_min = freqs[det.bbox_rows[0]] if det.bbox_rows[0] < len(freqs) else freqs[0]
                    f_max = freqs[det.bbox_rows[1]] if det.bbox_rows[1] < len(freqs) else freqs[-1]

                    # Get detection label if set by filters
                    det_label = getattr(det, 'detection_label', det.template_name)
                    det_color = getattr(det, 'detection_color', '#ff0000')

                    # Build detection dict
                    det_dict = {
                        'station': self.station,
                        'channel': self.channel,
                        'time': abs_time.isoformat(),
                        'template_name': det.template_name,
                        'detection_label': det_label,
                        'detection_color': det_color,
                        'peak_value': float(det.peak_value),
                        'freq_min': float(f_min),
                        'freq_max': float(f_max),
                        'duration': float(times[det.bbox_cols[1]] - times[det.bbox_cols[0]]) if det.bbox_cols[1] < len(times) else 0.0
                    }

                    detections_list.append(det_dict)
                    self.status_update.emit(f"DETECTION: {det_label} at {abs_time} ({f_min:.1f}-{f_max:.1f} Hz) score={det.peak_value:.3f}")

        except Exception as e:
            self.error_occurred.emit(f"Detection failed: {e}")
            import traceback
            traceback.print_exc()

        return detections_list

    def _apply_detection_filters(self, detections, sxx_db, times, freqs, det_config):
        """Apply advanced detection filters based on config"""
        if not det_config:
            return detections

        filtered = []

        # Parse harmonic ranges if present
        harmonic_config = self._parse_harmonic_ranges(det_config.get('harmonics_allowed', ''))
        harmonic_requirement = det_config.get('harmonic_requirement', 2)
        reject_gaps = det_config.get('reject_gaps', False)
        gap_threshold = det_config.get('gap_threshold', 0.001)

        # If no filtering enabled, return all
        if not harmonic_config and not reject_gaps:
            return detections

        for det in detections:
            # Get frequency of this detection
            freq = freqs[det.peak_row] if det.peak_row < len(freqs) else 0.0

            # Check harmonic range if enabled
            if harmonic_config:
                harmonic_ranges = harmonic_config['ranges']
                detection_name = harmonic_config['name']
                detection_color = harmonic_config['color']

                # Check if frequency falls in any allowed range
                in_range = any(r[0] <= freq <= r[1] for r in harmonic_ranges)
                if not in_range:
                    continue  # Skip out-of-range detections

                # Tag detection with label and color
                det.detection_label = detection_name
                det.detection_color = detection_color

            # Check for data gap if enabled
            if reject_gaps and hasattr(self, 'detection_buffer'):
                # Get time range for this detection
                if det.bbox_cols[0] < len(times) and det.bbox_cols[1] < len(times):
                    t_start = times[det.bbox_cols[0]]
                    t_end = times[det.bbox_cols[1]]

                    # Convert to sample indices in buffer
                    start_sample = int(t_start * self.sample_rate)
                    end_sample = int(t_end * self.sample_rate)

                    # Get buffer as array
                    buffer_array = np.array(self.detection_buffer)

                    # Clamp to buffer bounds
                    start_sample = max(0, min(start_sample, len(buffer_array) - 1))
                    end_sample = max(0, min(end_sample, len(buffer_array)))

                    if end_sample > start_sample:
                        # Check if signal is near zero (gap)
                        signal_segment = buffer_array[start_sample:end_sample]

                        # Count actual zeros vs near-zero
                        zero_count = np.sum(signal_segment == 0.0)
                        zero_fraction = zero_count / len(signal_segment)

                        # Use configured gap_threshold instead of hardcoded 90%
                        # gap_threshold is fraction (0.0 to 1.0), e.g., 0.9 = 90%
                        if zero_fraction > gap_threshold:
                            continue  # Skip gap detections

            filtered.append(det)

        return filtered

    def _parse_harmonic_ranges(self, harmonics_text):
        """
        Parse harmonics allowed text
        Format: [["name", "color", [min1, max1], [min2, max2], ...]]
        """
        if not harmonics_text or not harmonics_text.strip():
            return None

        try:
            import ast
            parsed = ast.literal_eval(harmonics_text)

            if not isinstance(parsed, list) or len(parsed) == 0:
                return None

            # Check if it's the new format: [["name", "color", [ranges]]]
            if isinstance(parsed[0], list) and len(parsed[0]) >= 3:
                if isinstance(parsed[0][0], str) and isinstance(parsed[0][1], str):
                    detection_name = parsed[0][0]
                    detection_color = parsed[0][1]
                    ranges = parsed[0][2:]  # Remaining items are frequency ranges

                    # Validate ranges
                    for r in ranges:
                        if not isinstance(r, list) or len(r) != 2:
                            return None
                        if r[0] >= r[1]:
                            return None

                    return {
                        'name': detection_name,
                        'color': detection_color,
                        'ranges': ranges
                    }

            # Old format: [[min1, max1], [min2, max2], ...]
            for r in parsed:
                if not isinstance(r, list) or len(r) != 2:
                    return None
                if r[0] >= r[1]:
                    return None

            return {
                'name': 'detection',
                'color': '#ff0000',
                'ranges': parsed
            }

        except Exception as e:
            print(f"Error parsing harmonic ranges: {e}")
            return None

    def stop(self):
        """Stop the streaming worker"""
        self.is_running = False

    def pause(self):
        """Pause streaming"""
        self.is_paused = True

    def resume(self):
        """Resume streaming"""
        self.is_paused = False


class LiveDetectionPanel(QtWidgets.QWidget):
    """UI Panel for live detection controls and display"""

    def __init__(self, parent=None):
        super().__init__(parent)

        self.worker = None
        self.template_bank = {}
        self.detection_config = {}
        self.spectrogram_display = None  # Will be set by parent if display widget is available
        self.correlation_display = None  # Will be set by parent for correlation matrix display
        self.detection_overlays = []  # Track detection overlays for cleanup

        self._build_ui()

    def _build_ui(self):
        """Build the live detection UI"""
        main_layout = QtWidgets.QVBoxLayout(self)

        # === Configuration Group ===
        config_group = QtWidgets.QGroupBox('Live Stream Configuration')
        config_layout = QtWidgets.QGridLayout()

        # Connection settings
        config_layout.addWidget(QtWidgets.QLabel('Connection String:'), 0, 0)
        self.conn_edit = QtWidgets.QLineEdit()
        self.conn_edit.setPlaceholderText('user:password@tns_alias or @tns_alias')
        config_layout.addWidget(self.conn_edit, 0, 1, 1, 3)

        config_layout.addWidget(QtWidgets.QLabel('CSS Table:'), 1, 0)
        self.table_edit = QtWidgets.QLineEdit('wfdisc')
        config_layout.addWidget(self.table_edit, 1, 1)

        config_layout.addWidget(QtWidgets.QLabel('Station:'), 1, 2)
        self.station_edit = QtWidgets.QLineEdit()
        self.station_edit.setPlaceholderText('STA')
        config_layout.addWidget(self.station_edit, 1, 3)

        config_layout.addWidget(QtWidgets.QLabel('Channel:'), 2, 0)
        self.channel_edit = QtWidgets.QLineEdit()
        self.channel_edit.setPlaceholderText('CHN')
        config_layout.addWidget(self.channel_edit, 2, 1)

        # Streaming parameters
        config_layout.addWidget(QtWidgets.QLabel('Window Duration (s):'), 2, 2)
        self.window_duration_edit = QtWidgets.QLineEdit('600')
        self.window_duration_edit.setToolTip('Initial historical data to load (should match Display Window)')
        config_layout.addWidget(self.window_duration_edit, 2, 3)

        config_layout.addWidget(QtWidgets.QLabel('New Data Length (s):'), 3, 0)
        self.new_data_edit = QtWidgets.QLineEdit('5')
        config_layout.addWidget(self.new_data_edit, 3, 1)

        config_layout.addWidget(QtWidgets.QLabel('Update Interval (s):'), 3, 2)
        self.interval_edit = QtWidgets.QLineEdit('5')
        config_layout.addWidget(self.interval_edit, 3, 3)

        config_layout.addWidget(QtWidgets.QLabel('Display Window (s):'), 4, 0)
        self.display_duration_edit = QtWidgets.QLineEdit('600')
        self.display_duration_edit.setToolTip('Duration of spectrogram history to display (default: 600s = 10 min)')
        config_layout.addWidget(self.display_duration_edit, 4, 1)

        config_group.setLayout(config_layout)
        main_layout.addWidget(config_group)

        # === Detection Configuration Group ===
        det_config_group = QtWidgets.QGroupBox('Detection Configuration')
        det_config_layout = QtWidgets.QGridLayout()

        # Template bank loading
        det_config_layout.addWidget(QtWidgets.QLabel('Template Bank:'), 0, 0)
        self.template_path_edit = QtWidgets.QLineEdit()
        self.template_path_edit.setPlaceholderText('Path to template bank .npz file')
        det_config_layout.addWidget(self.template_path_edit, 0, 1, 1, 2)

        self.load_templates_btn = QtWidgets.QPushButton('Load Templates')
        self.load_templates_btn.clicked.connect(self.load_template_bank)
        det_config_layout.addWidget(self.load_templates_btn, 0, 3)

        # Detection JSON loading
        det_config_layout.addWidget(QtWidgets.QLabel('Detection Config:'), 1, 0)
        self.det_config_edit = QtWidgets.QLineEdit()
        self.det_config_edit.setPlaceholderText('Path to detection config .json file')
        det_config_layout.addWidget(self.det_config_edit, 1, 1, 1, 2)

        self.load_det_config_btn = QtWidgets.QPushButton('Load Config')
        self.load_det_config_btn.clicked.connect(self.load_detection_config)
        det_config_layout.addWidget(self.load_det_config_btn, 1, 3)

        # Threshold parameters (can be overridden by JSON)
        det_config_layout.addWidget(QtWidgets.QLabel('High Threshold:'), 2, 0)
        self.high_thresh_edit = QtWidgets.QLineEdit('99.5')
        det_config_layout.addWidget(self.high_thresh_edit, 2, 1)

        det_config_layout.addWidget(QtWidgets.QLabel('Low Threshold:'), 2, 2)
        self.low_thresh_edit = QtWidgets.QLineEdit('98.0')
        det_config_layout.addWidget(self.low_thresh_edit, 2, 3)

        det_config_group.setLayout(det_config_layout)
        main_layout.addWidget(det_config_group)

        # === Spectrogram Parameters Group ===
        spec_group = QtWidgets.QGroupBox('Spectrogram Parameters')
        spec_layout = QtWidgets.QGridLayout()

        # Decimation, window, overlap
        spec_layout.addWidget(QtWidgets.QLabel('Decimation:'), 0, 0)
        self.decimation_edit = QtWidgets.QLineEdit('1')
        self.decimation_edit.setToolTip('Decimation factor for downsampling (1 = no decimation)')
        spec_layout.addWidget(self.decimation_edit, 0, 1)

        spec_layout.addWidget(QtWidgets.QLabel('Window (s):'), 0, 2)
        self.window_edit = QtWidgets.QLineEdit('0.25')
        self.window_edit.setToolTip('STFT window length in seconds')
        spec_layout.addWidget(self.window_edit, 0, 3)

        spec_layout.addWidget(QtWidgets.QLabel('Overlap %:'), 0, 4)
        self.overlap_edit = QtWidgets.QLineEdit('90')
        self.overlap_edit.setToolTip('Overlap percentage between windows')
        spec_layout.addWidget(self.overlap_edit, 0, 5)

        # Whitening options
        spec_layout.addWidget(QtWidgets.QLabel('Whitening:'), 1, 0)
        self.vertical_whiten_check = QtWidgets.QCheckBox('Vertical')
        self.vertical_whiten_check.setToolTip('Subtract column-wise median (frequency whitening)')
        spec_layout.addWidget(self.vertical_whiten_check, 1, 1)

        self.horizontal_whiten_check = QtWidgets.QCheckBox('Horizontal')
        self.horizontal_whiten_check.setToolTip('Subtract row-wise median (time whitening)')
        spec_layout.addWidget(self.horizontal_whiten_check, 1, 2)

        spec_group.setLayout(spec_layout)
        main_layout.addWidget(spec_group)

        # === Control Buttons ===
        control_layout = QtWidgets.QHBoxLayout()

        self.test_btn = QtWidgets.QPushButton('Test Connection')
        self.test_btn.clicked.connect(self.test_connection)
        self.test_btn.setStyleSheet('QPushButton { background-color: #3498db; font-weight: bold; padding: 10px; }')
        control_layout.addWidget(self.test_btn)

        self.start_btn = QtWidgets.QPushButton('Start Streaming')
        self.start_btn.clicked.connect(self.start_streaming)
        self.start_btn.setStyleSheet('QPushButton { background-color: #2ecc71; font-weight: bold; padding: 10px; }')
        control_layout.addWidget(self.start_btn)

        self.pause_btn = QtWidgets.QPushButton('Pause')
        self.pause_btn.clicked.connect(self.pause_streaming)
        self.pause_btn.setEnabled(False)
        control_layout.addWidget(self.pause_btn)

        self.stop_btn = QtWidgets.QPushButton('Stop')
        self.stop_btn.clicked.connect(self.stop_streaming)
        self.stop_btn.setEnabled(False)
        self.stop_btn.setStyleSheet('QPushButton { background-color: #e74c3c; font-weight: bold; }')
        control_layout.addWidget(self.stop_btn)

        main_layout.addLayout(control_layout)

        # === Status Display ===
        status_group = QtWidgets.QGroupBox('Status')
        status_layout = QtWidgets.QVBoxLayout()

        self.status_label = QtWidgets.QLabel('Ready')
        self.status_label.setStyleSheet('QLabel { font-weight: bold; padding: 5px; }')
        status_layout.addWidget(self.status_label)

        self.countdown_label = QtWidgets.QLabel('Next update in: --')
        status_layout.addWidget(self.countdown_label)

        status_group.setLayout(status_layout)
        main_layout.addWidget(status_group)

        # === Detection Log ===
        log_group = QtWidgets.QGroupBox('Detection Log')
        log_layout = QtWidgets.QVBoxLayout()

        self.detection_log = QtWidgets.QTextEdit()
        self.detection_log.setReadOnly(True)
        self.detection_log.setMaximumHeight(200)
        log_layout.addWidget(self.detection_log)

        self.clear_log_btn = QtWidgets.QPushButton('Clear Log')
        self.clear_log_btn.clicked.connect(lambda: self.detection_log.clear())
        log_layout.addWidget(self.clear_log_btn)

        log_group.setLayout(log_layout)
        main_layout.addWidget(log_group)

        main_layout.addStretch()

    def load_template_bank(self):
        """Load template bank from file"""
        from template_bank_io import load_template_bank

        filepath = self.template_path_edit.text().strip()
        if not filepath:
            filepath, _ = QtWidgets.QFileDialog.getOpenFileName(
                self, 'Load Template Bank', '', 'NumPy template bank (*.npz)'
            )
            if not filepath:
                return
            self.template_path_edit.setText(filepath)

        try:
            self.template_bank = load_template_bank(filepath)
            self.status_label.setText(f'Loaded {len(self.template_bank)} templates from {Path(filepath).name}')
            self.status_label.setStyleSheet('QLabel { color: green; font-weight: bold; padding: 5px; }')
        except Exception as e:
            self.status_label.setText(f'Failed to load templates: {e}')
            self.status_label.setStyleSheet('QLabel { color: red; font-weight: bold; padding: 5px; }')

    def load_detection_config(self):
        """Load detection configuration from JSON file"""
        filepath = self.det_config_edit.text().strip()
        if not filepath:
            filepath, _ = QtWidgets.QFileDialog.getOpenFileName(
                self, 'Load Detection Config', '', 'JSON files (*.json)'
            )
            if not filepath:
                return
            self.det_config_edit.setText(filepath)

        try:
            with open(filepath, 'r') as f:
                self.detection_config = json.load(f)

            # Update UI fields if present in config
            if 'high_threshold' in self.detection_config:
                self.high_thresh_edit.setText(str(self.detection_config['high_threshold']))
            if 'low_threshold' in self.detection_config:
                self.low_thresh_edit.setText(str(self.detection_config['low_threshold']))

            self.status_label.setText(f'Loaded detection config from {Path(filepath).name}')
            self.status_label.setStyleSheet('QLabel { color: green; font-weight: bold; padding: 5px; }')
        except Exception as e:
            self.status_label.setText(f'Failed to load config: {e}')
            self.status_label.setStyleSheet('QLabel { color: red; font-weight: bold; padding: 5px; }')

    def test_connection(self):
        """Test database connection and data availability"""
        # Validation
        if not self.station_edit.text().strip() or not self.channel_edit.text().strip():
            QtWidgets.QMessageBox.warning(self, 'Error', 'Please enter station and channel')
            return

        self.status_label.setText('Testing connection...')
        self.status_label.setStyleSheet('QLabel { color: blue; font-weight: bold; padding: 5px; }')
        self.test_btn.setEnabled(False)
        QtWidgets.QApplication.processEvents()

        try:
            # Get parameters
            conn_str = self.conn_edit.text().strip()
            css_table = self.table_edit.text().strip()
            station = self.station_edit.text().strip()
            channel = self.channel_edit.text().strip()
            window_dur = float(self.window_duration_edit.text())

            # Calculate test time (last 60 seconds)
            end_time = datetime.now(timezone.utc)
            start_time = end_time - timedelta(seconds=window_dur)
            start_time_str = start_time.strftime("%Y-%m-%d %H:%M:%S")

            # Try to load a small amount of data
            self.detection_log.append(f'<b>Testing connection:</b>')
            self.detection_log.append(f'  Station: {station}')
            self.detection_log.append(f'  Channel: {channel}')
            self.detection_log.append(f'  Table: {css_table}')
            self.detection_log.append(f'  Time: {start_time_str} + {window_dur}s')
            self.detection_log.append(f'  Connection: {conn_str}')
            self.detection_log.append(f'<i>Loading data...</i>')
            QtWidgets.QApplication.processEvents()

            data, fs, start_dt, duration = load_ndc_data(
                conn_str,
                css_table,
                station,
                channel,
                start_time_str,
                window_dur
            )

            if data is None:
                self.status_label.setText('Connection test FAILED')
                self.status_label.setStyleSheet('QLabel { color: red; font-weight: bold; padding: 5px; }')
                self.detection_log.append(
                    '<span style="color: red;"><b>FAILED:</b> No data returned. '
                    'Check console for detailed error messages.</span>'
                )
                QtWidgets.QMessageBox.critical(
                    self,
                    'Connection Test Failed',
                    f'Failed to load data for {station}.{channel}\n\n'
                    f'Possible issues:\n'
                    f'1. No wfdisc rows found for this time range\n'
                    f'2. Station or channel name incorrect\n'
                    f'3. Database connection failed\n'
                    f'4. TNS_ADMIN not set correctly\n\n'
                    f'Check the console output for detailed error messages.'
                )
            else:
                self.status_label.setText('Connection test PASSED')
                self.status_label.setStyleSheet('QLabel { color: green; font-weight: bold; padding: 5px; }')
                self.detection_log.append(
                    f'<span style="color: green;"><b>SUCCESS:</b> Loaded {len(data)} samples at {fs} Hz</span>'
                )
                self.detection_log.append(
                    f'  Duration: {duration:.1f}s, Start: {start_dt}'
                )
                QtWidgets.QMessageBox.information(
                    self,
                    'Connection Test Passed',
                    f'Successfully loaded data for {station}.{channel}\n\n'
                    f'Samples: {len(data)}\n'
                    f'Sample Rate: {fs} Hz\n'
                    f'Duration: {duration:.1f}s\n'
                    f'Start Time: {start_dt}\n\n'
                    f'Ready to start streaming!'
                )

        except Exception as e:
            self.status_label.setText('Connection test ERROR')
            self.status_label.setStyleSheet('QLabel { color: red; font-weight: bold; padding: 5px; }')
            self.detection_log.append(f'<span style="color: red;"><b>ERROR:</b> {e}</span>')
            QtWidgets.QMessageBox.critical(
                self,
                'Connection Test Error',
                f'Exception during connection test:\n\n{e}\n\n'
                f'Check the console for detailed traceback.'
            )
            import traceback
            traceback.print_exc()
        finally:
            self.test_btn.setEnabled(True)

    def start_streaming(self):
        """Start the live streaming worker"""
        # Validation
        if not self.template_bank:
            QtWidgets.QMessageBox.warning(self, 'Error', 'Please load a template bank first')
            return

        if not self.station_edit.text().strip() or not self.channel_edit.text().strip():
            QtWidgets.QMessageBox.warning(self, 'Error', 'Please enter station and channel')
            return

        # Build config
        config = {
            'connection_string': self.conn_edit.text().strip(),
            'css_table': self.table_edit.text().strip(),
            'station': self.station_edit.text().strip(),
            'channel': self.channel_edit.text().strip(),
            'template_bank': self.template_bank,
            'detection_config': self.detection_config or {
                'high_mode': 'percentile',
                'high_value': float(self.high_thresh_edit.text()),
                'low_mode': 'percentile',
                'low_value': float(self.low_thresh_edit.text()),
            },
            'window_duration': float(self.window_duration_edit.text()),
            'new_data_length': float(self.new_data_edit.text()),
            'update_interval': float(self.interval_edit.text()),
            'display_duration': float(self.display_duration_edit.text()),
            'spectrogram_params': {
                'decimation': int(self.decimation_edit.text()),
                'window_seconds': float(self.window_edit.text()),
                'overlap_percent': float(self.overlap_edit.text()),
                'vertical_whiten': self.vertical_whiten_check.isChecked(),
                'horizontal_whiten': self.horizontal_whiten_check.isChecked(),
            }
        }

        # Create worker
        self.worker = LiveDetectionWorker(config)

        # Connect signals
        self.worker.status_update.connect(self.on_status_update)
        self.worker.error_occurred.connect(self.on_error)
        self.worker.new_detection.connect(self.on_new_detection)
        self.worker.countdown_update.connect(self.on_countdown_update)
        self.worker.new_spectrogram.connect(self.on_new_spectrogram)
        self.worker.new_correlation.connect(self.on_new_correlation)

        # Update UI
        self.start_btn.setEnabled(False)
        self.pause_btn.setEnabled(True)
        self.stop_btn.setEnabled(True)
        self.status_label.setText('Starting...')
        self.status_label.setStyleSheet('QLabel { color: blue; font-weight: bold; padding: 5px; }')

        # Start worker
        self.worker.start()

    def pause_streaming(self):
        """Pause streaming"""
        if self.worker:
            if self.worker.is_paused:
                self.worker.resume()
                self.pause_btn.setText('Pause')
                self.status_label.setText('Streaming (resumed)')
            else:
                self.worker.pause()
                self.pause_btn.setText('Resume')
                self.status_label.setText('Streaming (paused)')

    def stop_streaming(self):
        """Stop streaming"""
        if self.worker:
            self.worker.stop()
            self.worker.wait()
            self.worker = None

        # Update UI
        self.start_btn.setEnabled(True)
        self.pause_btn.setEnabled(False)
        self.stop_btn.setEnabled(False)
        self.pause_btn.setText('Pause')
        self.status_label.setText('Stopped')
        self.status_label.setStyleSheet('QLabel { color: red; font-weight: bold; padding: 5px; }')
        self.countdown_label.setText('Next update in: --')

    def on_status_update(self, message):
        """Handle status updates"""
        self.status_label.setText(message)
        print(f"[LIVE] {message}")

    def on_error(self, error_msg):
        """Handle errors"""
        self.status_label.setText(f'ERROR: {error_msg}')
        self.status_label.setStyleSheet('QLabel { color: red; font-weight: bold; padding: 5px; }')
        self.detection_log.append(f'<span style="color: red;"><b>ERROR:</b> {error_msg}</span>')
        print(f"[ERROR] {error_msg}")

    def on_new_detection(self, det_dict):
        """Handle new detection - log and plot on spectrogram"""
        time_str = det_dict['time']
        template = det_dict['template_name']
        det_label = det_dict.get('detection_label', template)  # Use label if available
        det_color = det_dict.get('detection_color', '#00ff00')  # Use color if available
        freq_range = f"{det_dict['freq_min']:.1f}-{det_dict['freq_max']:.1f} Hz"
        score = det_dict['peak_value']

        # Use detection color for the log entry
        log_entry = f'<span style="color: {det_color};"><b>[{time_str}]</b> {det_label} @ {freq_range} (score: {score:.3f})</span>'
        self.detection_log.append(log_entry)

        # Scroll to bottom
        self.detection_log.verticalScrollBar().setValue(
            self.detection_log.verticalScrollBar().maximum()
        )

        # Plot detection on spectrogram if display is available
        if self.spectrogram_display is not None:
            self._plot_detection_on_spectrogram(det_dict)

        # Plot detection on correlation matrix if display is available
        if self.correlation_display is not None:
            self._plot_detection_on_correlation(det_dict)

    def on_countdown_update(self, remaining, interval):
        """Update countdown display"""
        self.countdown_label.setText(f'Next update in: {remaining:.1f}s / {interval:.1f}s')

    def on_new_spectrogram(self, sxx_db, times, freqs, start_time):
        """Handle new spectrogram (can be connected to display widget)"""
        # Update display if available
        if self.spectrogram_display is not None:
            try:
                # Calculate duration from times array
                duration = float(times[-1] - times[0]) if len(times) > 1 else 1.0

                # Get sample rate from freqs (Nyquist frequency * 2)
                fs = float(freqs[-1] * 2) if len(freqs) > 0 else 1.0

                # Update the image panel
                self.spectrogram_display.set_image(
                    sxx_db,
                    times,
                    freqs,
                    duration,
                    fs,
                    start_time
                )
            except Exception as e:
                print(f"Failed to update spectrogram display: {e}")

    def _plot_detection_on_spectrogram(self, det_dict):
        """Plot detection contour/bounding box on live spectrogram display"""
        try:
            # Get detection info
            det_color = det_dict.get('detection_color', '#ff0000')
            freq_min = det_dict['freq_min']
            freq_max = det_dict['freq_max']

            # Get time offset for plotting (relative to display start time)
            time_offset = det_dict.get('time_offset', 0.0)
            duration = det_dict.get('duration', 0.0)

            # For now, draw a simple bounding box
            # Time range
            t0 = time_offset
            t1 = time_offset + duration

            # Frequency range
            f0 = freq_min
            f1 = freq_max

            # Create a rectangle ROI to mark the detection
            width = max(1e-3, t1 - t0)
            height = max(1.0, f1 - f0)

            rect = pg.RectROI(
                (t0, f0),
                (width, height),
                pen=pg.mkPen(det_color, width=2),
                movable=False,
                removable=False,
                rotatable=False,
                resizable=False
            )

            # Add to spectrogram display
            self.spectrogram_display.image_view.view.addItem(rect)
            self.detection_overlays.append(rect)

            # Limit overlay count to prevent clutter (keep last 100)
            if len(self.detection_overlays) > 100:
                old_rect = self.detection_overlays.pop(0)
                self.spectrogram_display.image_view.view.removeItem(old_rect)

        except Exception as e:
            print(f"Failed to plot detection on spectrogram: {e}")

    def _plot_detection_on_correlation(self, det_dict):
        """Plot detection contour/bounding box on live correlation matrix display"""
        try:
            # Get detection info
            det_color = det_dict.get('detection_color', '#ff0000')
            freq_min = det_dict['freq_min']
            freq_max = det_dict['freq_max']

            # Get time offset for plotting (relative to detection buffer)
            time_offset = det_dict.get('time_offset', 0.0)
            duration = det_dict.get('duration', 0.0)

            # Time range
            t0 = time_offset
            t1 = time_offset + duration

            # Frequency range
            f0 = freq_min
            f1 = freq_max

            # Create a rectangle ROI to mark the detection
            width = max(1e-3, t1 - t0)
            height = max(1.0, f1 - f0)

            rect = pg.RectROI(
                (t0, f0),
                (width, height),
                pen=pg.mkPen(det_color, width=3, style=QtCore.Qt.DashLine),  # Dashed line to distinguish from spectrogram
                movable=False,
                removable=False,
                rotatable=False,
                resizable=False
            )

            # Add to correlation display
            self.correlation_display.image_view.view.addItem(rect)
            self.detection_overlays.append(rect)

            # Limit overlay count (shared with spectrogram overlays)
            if len(self.detection_overlays) > 100:
                old_rect = self.detection_overlays.pop(0)
                # Try removing from both displays
                try:
                    self.spectrogram_display.image_view.view.removeItem(old_rect)
                except:
                    pass
                try:
                    self.correlation_display.image_view.view.removeItem(old_rect)
                except:
                    pass

        except Exception as e:
            print(f"Failed to plot detection on correlation: {e}")

    def on_new_correlation(self, responses, times, freqs, buffer_start_time):
        """Handle new correlation matrix - display on correlation panel"""
        if self.correlation_display is None:
            return

        try:
            # Stack all template responses (using max like GANON does)
            if len(responses) == 0:
                return

            # Stack correlation maps
            from template_matcher import stack_correlation_maps
            stacked_corr = stack_correlation_maps(responses, mode='max')

            if stacked_corr is not None:
                # Calculate duration from times
                duration = float(times[-1] - times[0]) if len(times) > 1 else 1.0

                # Get sample rate from freqs (Nyquist * 2)
                fs = float(freqs[-1] * 2) if len(freqs) > 0 else 1.0

                # Update correlation display with actual buffer start time
                self.correlation_display.set_image(
                    stacked_corr,
                    times,
                    freqs,
                    duration,
                    fs,
                    buffer_start_time  # Use actual buffer start time, not dummy
                )

                print(f"[LIVE] Updated correlation display: {stacked_corr.shape}")
                print(f"       Buffer time: {buffer_start_time.strftime('%H:%M:%S')} to {(buffer_start_time + timedelta(seconds=duration)).strftime('%H:%M:%S')}")

        except Exception as e:
            print(f"Failed to update correlation display: {e}")
            import traceback
            traceback.print_exc()

