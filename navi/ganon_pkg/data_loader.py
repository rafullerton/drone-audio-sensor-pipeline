#!/usr/bin/env python
"""
Data loader module for GANON
Handles loading waveform data from WAV files and NDC database
"""

import os
import numpy as np
from pathlib import Path
from datetime import datetime, timezone
from scipy.io import wavfile

# NDC (seismic-database) waveform source is OPTIONAL and only used by
# load_ndc_data(). Import its heavy stack (sqlalchemy/obspy/pisces) LAZILY so the
# common WAV/FLAC path never attempts it (and never prints a warning when it's
# absent). _ensure_ndc() binds the backend names on first NDC use.
NDC_AVAILABLE = None          # None = not checked yet; set True/False on first use
NDC_IMPORT_ERROR = None


def _ensure_ndc() -> bool:
    """Import the optional NDC backend on first use; return whether it's available."""
    global NDC_AVAILABLE, NDC_IMPORT_ERROR
    global sa, Session, Stream, Trace, UTCDateTime, bandpass, request, css, wfdisc2trace
    if NDC_AVAILABLE is not None:
        return NDC_AVAILABLE
    try:
        import sqlalchemy as sa
        from sqlalchemy.orm import Session
        from obspy import Stream, Trace, UTCDateTime
        from obspy.signal.filter import bandpass
        import pisces.request as request
        import pisces.schema.css3 as css
        from pisces.io.trace import wfdisc2trace
        NDC_AVAILABLE = True
    except ImportError as e:
        NDC_AVAILABLE = False
        NDC_IMPORT_ERROR = str(e)
    return NDC_AVAILABLE


EPOCH = datetime(1970, 1, 1, tzinfo=timezone.utc)

# Cache for wfdisc models to avoid recreating them
_wfdisc_model_cache = {}

# Cache for database engines to avoid reconnecting every time
_engine_cache = {}


def get_or_create_engine(connection_string: str):
    """Get cached engine or create new one if connection string changed"""
    if connection_string in _engine_cache:
        print("  Using cached database engine")
        return _engine_cache[connection_string]

    print("  Creating new database engine...")
    if ':' not in connection_string:
        # Wallet authentication: username@alias
        print("  Using wallet authentication")
        engine = sa.create_engine(
            "oracle://",
            connect_args={
                "dsn": connection_string,
                "encoding": "UTF-8",
            }
        )
    else:
        # Password authentication: user:pass@alias
        print("  Using password authentication")
        engine = sa.create_engine("oracle://" + connection_string)

    print("  Engine created successfully")
    _engine_cache[connection_string] = engine
    return engine


def make_wfdisc_model(table_name: str):
    """Create a dynamic wfdisc model class for the specified table name"""
    # Return cached model if it exists
    if table_name in _wfdisc_model_cache:
        return _wfdisc_model_cache[table_name]

    # Import at function level to avoid circular import issues
    from sqlalchemy import UniqueConstraint, PrimaryKeyConstraint
    from sqlalchemy.orm import declared_attr

    class Wfdisc(css.Wfdisc):
        __tablename__ = table_name

        @declared_attr
        def __table_args__(cls):
            # Return the standard Wfdisc table args with extend_existing
            return (
                UniqueConstraint('wfid', 'dir', 'dfile'),
                PrimaryKeyConstraint('wfid'),
                {'extend_existing': True}
            )

    # Cache the model
    _wfdisc_model_cache[table_name] = Wfdisc
    return Wfdisc


def read_wfdisc_direct(wfdisc_row):
    """
    Directly read binary waveform data from wfdisc row.
    Bypasses pisces wfdisc2trace for better performance.

    Supports common datatypes: s4, i4, t4, f4, s2, i2
    """
    try:
        # Check if dfile ends with .sac - if so, use wfdisc2trace
        if wfdisc_row.dfile.endswith('.sac'):
            print(f"      Using wfdisc2trace for SAC file: {wfdisc_row.dfile}")
            return wfdisc2trace(wfdisc_row)

        # Get file info
        filepath = os.path.join(wfdisc_row.dir, wfdisc_row.dfile)
        foff = int(wfdisc_row.foff)
        nsamp = int(wfdisc_row.nsamp)
        datatype = wfdisc_row.datatype.strip().lower()

        print(f"      File: {filepath}")
        print(f"      Offset: {foff}, Samples: {nsamp}, Datatype: {datatype}")

        # Skip empty segments
        if nsamp == 0:
            print(f"      Warning: nsamp=0, skipping")
            return None

        # Map datatype to numpy dtype
        dtype_map = {
            's4': np.dtype('>i4'),  # big-endian int32
            'i4': np.dtype('<i4'),  # little-endian int32
            't4': np.dtype('>f4'),  # big-endian float32 (CSS3.0 standard)
            'f4': np.dtype('>f4'),  # big-endian float32
            's2': np.dtype('>i2'),  # big-endian int16
            'i2': np.dtype('<i2'),  # little-endian int16
        }

        if datatype not in dtype_map:
            # Fallback to wfdisc2trace for unsupported types
            print(f"      Unsupported datatype {datatype}, using wfdisc2trace fallback")
            return wfdisc2trace(wfdisc_row)

        dtype = dtype_map[datatype]
        bytes_per_sample = dtype.itemsize
        nbytes = nsamp * bytes_per_sample

        print(f"      Reading {nbytes} bytes from file...")

        # Check if file exists
        if not os.path.exists(filepath):
            print(f"      ERROR: File does not exist: {filepath}")
            return None

        # Read binary data
        with open(filepath, 'rb', buffering=1024*1024) as f:
            f.seek(foff)
            data_bytes = f.read(nbytes)

        if len(data_bytes) != nbytes:
            print(f"      Warning: Expected {nbytes} bytes, got {len(data_bytes)}")
            return None

        # Decode to numpy array
        data = np.frombuffer(data_bytes, dtype=dtype)
        data = np.nan_to_num(data, copy=True)  # copy=True since frombuffer creates read-only array

        print(f"      Decoded {len(data)} samples, data range: [{np.min(data)}, {np.max(data)}]")

        # Create ObsPy Trace
        trace = Trace(data=data)
        trace.stats.station = wfdisc_row.sta
        trace.stats.channel = wfdisc_row.chan
        trace.stats.sampling_rate = float(wfdisc_row.samprate)
        trace.stats.starttime = UTCDateTime(float(wfdisc_row.time))
        trace.stats.npts = nsamp

        # Optional: add calib if available
        if hasattr(wfdisc_row, 'calib'):
            trace.stats.calib = float(wfdisc_row.calib)

        return trace

    except Exception as e:
        # Fallback to wfdisc2trace on error
        print(f"      ERROR in read_wfdisc_direct: {e}")
        try:
            print(f"      Attempting wfdisc2trace fallback...")
            return wfdisc2trace(wfdisc_row)
        except Exception as e2:
            print(f"      ERROR in wfdisc2trace fallback: {e2}")
            return None


def load_wav_file(wav_path: str):
    """
    Load a WAV file and return signal data and metadata.

    Args:
        wav_path: Path to WAV file

    Returns:
        tuple: (signal, sample_rate, start_time, duration_seconds)
               Returns (None, None, None, None) on error
    """
    wav_path = Path(wav_path)
    if not wav_path.exists():
        print(f"File not found: {wav_path}")
        return None, None, None, None

    try:
        fs, data = wavfile.read(str(wav_path))
    except Exception as exc:
        print(f"Failed to read WAV: {exc}")
        return None, None, None, None

    if data.size == 0:
        print("WAV file contains no samples.")
        return None, None, None, None

    # Convert to mono if stereo
    if data.ndim > 1:
        data = data.mean(axis=1)

    # Convert to float and normalize
    data = data.astype(np.float64)
    peak = np.max(np.abs(data))
    if peak > 0:
        data = data / peak

    sample_rate = float(fs)
    duration_seconds = len(data) / sample_rate
    start_time = EPOCH  # Default to epoch for WAV files

    return data, sample_rate, start_time, duration_seconds


def load_ndc_data(connection_string: str, css_table: str, station: str, channel: str,
                  start_time_str: str, duration_seconds: float):
    """
    Load waveform data from NDC database.

    Args:
        connection_string: Database connection string (e.g., "user:pass@tns_alias" or "@tns_alias" for wallet)
        css_table: CSS table name (usually "wfdisc")
        station: Station code
        channel: Channel code
        start_time_str: Start time as string "YYYY-MM-DD HH:MM:SS"
        duration_seconds: Duration to load in seconds

    Returns:
        tuple: (signal, sample_rate, start_time, duration_seconds)
               Returns (None, None, None, None) on error
    """
    print("=" * 80)
    print("NDC DATA LOADING")
    print("=" * 80)

    if not _ensure_ndc():
        print(f"ERROR: NDC support not available: {NDC_IMPORT_ERROR}")
        return None, None, None, None

    print(f"Connection String: {connection_string}")
    print(f"CSS Table: {css_table}")
    print(f"Station: {station}")
    print(f"Channel: {channel}")
    print(f"Start Time: {start_time_str}")
    print(f"Duration: {duration_seconds} seconds")

    try:
        # Parse start time
        print("\n[1/6] Parsing start time...")
        start_dt = datetime.strptime(start_time_str, "%Y-%m-%d %H:%M:%S")
        start_dt = start_dt.replace(tzinfo=timezone.utc)
        start_epoch = (start_dt - EPOCH).total_seconds()
        end_epoch = start_epoch + duration_seconds
        print(f"  Start epoch: {start_epoch}")
        print(f"  End epoch: {end_epoch}")

        # Create or get cached database engine
        print("\n[2/6] Getting database engine...")
        engine = get_or_create_engine(connection_string)

        # Create wfdisc model
        print(f"\n[3/6] Creating wfdisc model for table: {css_table}")
        Wfdisc = make_wfdisc_model(css_table)

        # Query wfdisc rows
        print(f"\n[4/6] Querying wfdisc rows...")
        session = Session(bind=engine)
        wfdisc_rows = request.get_wfdisc_rows(
            session, Wfdisc,
            t1=start_epoch,
            t2=end_epoch,
            sta=station,
            chan=channel,
        )
        session.close()

        if not wfdisc_rows:
            print(f"  ERROR: No wfdisc rows found for {station}.{channel} at {start_time_str}")
            return None, None, None, None

        print(f"  Found {len(wfdisc_rows)} wfdisc rows for {station}.{channel}")

        # Print wfdisc row details
        for i, row in enumerate(wfdisc_rows):
            print(f"    Row {i+1}: time={row.time}, endtime={row.endtime}, nsamp={row.nsamp}, samprate={row.samprate}")
            print(f"           dir={row.dir}, dfile={row.dfile}")

        # Read traces from wfdisc rows
        print(f"\n[5/6] Reading {len(wfdisc_rows)} traces from wfdisc rows...")
        traces = []
        for i, row in enumerate(wfdisc_rows):
            print(f"  Reading trace {i+1}/{len(wfdisc_rows)}...")
            trace = read_wfdisc_direct(row)
            if trace is not None:
                print(f"    Success: {len(trace.data)} samples at {trace.stats.sampling_rate} Hz")
                traces.append(trace)
            else:
                print(f"    Failed to read trace")

        if not traces:
            print(f"  ERROR: Failed to read any traces for {station}.{channel}")
            return None, None, None, None

        print(f"  Successfully read {len(traces)} traces")

        # Merge traces into a stream
        print(f"\n[6/6] Merging traces into stream...")
        stream = Stream(traces)
        print(f"  Stream before merge: {len(stream)} traces")
        stream.merge(fill_value=0)
        print(f"  Stream after merge: {len(stream)} traces")

        if len(stream) == 0:
            print(f"  ERROR: Stream is empty after merge for {station}.{channel}")
            return None, None, None, None

        # Get the first (and should be only) trace after merge
        trace = stream[0]
        print(f"  Merged trace: {len(trace.data)} samples at {trace.stats.sampling_rate} Hz")
        print(f"  Trace start time: {trace.stats.starttime}")
        print(f"  Trace end time: {trace.stats.endtime}")

        # Trim to exact time window
        print(f"  Trimming to requested time window...")
        print(f"    Requested: {UTCDateTime(start_epoch)} to {UTCDateTime(end_epoch)}")
        trace.trim(UTCDateTime(start_epoch), UTCDateTime(end_epoch), pad=True, fill_value=0)
        print(f"  After trim: {len(trace.data)} samples")

        # Convert to numpy array
        print(f"  Converting to numpy array...")
        data = trace.data.astype(np.float64)
        data = np.nan_to_num(data)

        # Normalize
        peak = np.max(np.abs(data))
        if peak > 0:
            data = data / peak
            print(f"  Normalized by peak: {peak}")
        else:
            print(f"  Warning: Peak is zero, no normalization applied")

        sample_rate = float(trace.stats.sampling_rate)
        actual_duration = len(data) / sample_rate

        print(f"\n  SUCCESS: Loaded {len(data)} samples at {sample_rate} Hz ({actual_duration:.2f}s)")
        print("=" * 80)

        # Don't dispose the engine - keep it cached for reuse

        return data, sample_rate, start_dt, actual_duration

    except Exception as exc:
        print(f"\nERROR loading NDC data: {exc}")
        import traceback
        traceback.print_exc()
        print("=" * 80)
        return None, None, None, None
