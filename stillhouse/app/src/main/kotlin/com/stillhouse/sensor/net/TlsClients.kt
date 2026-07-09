// GENERATED COPY of phone/.../net/TlsClients.kt — edit the Bonded original + re-run
// stillhouse/tools/port_shared.sh. Do not hand-edit this file.
package com.stillhouse.sensor.net

import okhttp3.CertificatePinner
import okhttp3.HttpUrl.Companion.toHttpUrlOrNull
import okhttp3.OkHttpClient
import java.util.concurrent.ConcurrentHashMap
import java.util.concurrent.TimeUnit

/**
 * Per-host OkHttp clients with the Gen 3.23 TLS policy, shared by every phone
 * uplink (audio bursts, signed SoH, device-config, enrollment) so the policy
 * lives in one place.
 *
 * Certificate pinning (defeats a rogue trusted-CA MitM) is applied ONLY to the
 * **Azure Container Apps** edge — we pin the DigiCert intermediate + root that
 * sign those certs. A middle-man **gateway** (e.g. Cloud Run / AWS) presents a
 * DIFFERENT CA, so pinning DigiCert there fails every request (this is what
 * stuck a gateway-funneled phone in "reconnecting"). Non-Azure hosts use
 * standard system-trust TLS — still encrypted + cert-validated; the
 * gateway->ingest leg is separately TLS-validated. If Azure changes CA, update
 * these pins or direct connections fail closed.
 */
object TlsClients {

    private const val AZURE_SUFFIX = ".azurecontainerapps.us"
    private val byHost = ConcurrentHashMap<String, OkHttpClient>()

    /** A client appropriate for [url]'s host (cached per host). */
    fun forHost(url: String): OkHttpClient {
        val host = url.toHttpUrlOrNull()?.host.orEmpty()
        return byHost.getOrPut(host) { build(host) }
    }

    private fun build(host: String): OkHttpClient {
        val builder = OkHttpClient.Builder().callTimeout(20, TimeUnit.SECONDS)
        if (host.endsWith(AZURE_SUFFIX)) {
            builder.certificatePinner(
                CertificatePinner.Builder()
                    // DigiCert Global G2 TLS RSA SHA256 2020 CA1 (intermediate)
                    .add(host, "sha256/Wec45nQiFwKvHtuHxSAMGkt19k+uPSw9JlEkxhvYPHk=")
                    // DigiCert Global Root G2 (backup anchor)
                    .add(host, "sha256/i7WTqTvh0OioIruIfFR4kMPnBqrS2rdiVPl/s2uC/CY=")
                    .build()
            )
        }
        return builder.build()
    }
}
