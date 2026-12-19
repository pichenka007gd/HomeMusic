package com.eddyizm.tempus.homemusic

import android.content.Context
import android.net.ConnectivityManager
import android.net.Network
import android.net.NetworkCapabilities
import android.net.NetworkRequest
import android.os.SystemClock
import okhttp3.OkHttpClient
import okhttp3.Request
import java.util.concurrent.TimeUnit

/**
 * Wi-Fi can be on while the public site is not reachable through it (a blocked or broken route). Then the app asks
 * the system for mobile data and moves its own traffic there; back on a Wi-Fi that answers, it returns.
 */
object HomeNetwork {
    private const val TAG = "HomeNetwork"
    private const val TRY_EVERY_MS = 60_000L

    @Volatile private var cm: ConnectivityManager? = null
    @Volatile private var mobile: Network? = null
    @Volatile private var lastTry = 0L

    @JvmStatic
    fun install(context: Context) {
        if (cm != null) return
        cm = context.applicationContext.getSystemService(Context.CONNECTIVITY_SERVICE) as ConnectivityManager
    }

    /** Called when a request to the public Hub failed: use mobile data if Wi-Fi cannot reach the site. */
    @JvmStatic
    fun preferMobile(reason: String) {
        val cm = cm ?: return
        if (mobile != null) return
        val now = SystemClock.elapsedRealtime()
        if (now - lastTry < TRY_EVERY_MS) return
        val wifi = cm.activeNetwork ?: return
        val caps = cm.getNetworkCapabilities(wifi) ?: return
        if (!caps.hasTransport(NetworkCapabilities.TRANSPORT_WIFI)) return
        lastTry = now
        if (reachable(wifi)) return
        HubLog.w(TAG, "Wi-Fi cannot reach the site ($reason), asking for mobile data")
        try {
            cm.requestNetwork(NetworkRequest.Builder()
                .addTransportType(NetworkCapabilities.TRANSPORT_CELLULAR)
                .addCapability(NetworkCapabilities.NET_CAPABILITY_INTERNET)
                .build(), object : ConnectivityManager.NetworkCallback() {
                override fun onAvailable(network: Network) {
                    mobile = network
                    cm.bindProcessToNetwork(network)
                    HubLog.w(TAG, "using mobile data")
                }

                override fun onLost(network: Network) {
                    if (mobile === network) {
                        mobile = null
                        cm.bindProcessToNetwork(null)
                        HubLog.i(TAG, "mobile data lost")
                    }
                }
            })
        } catch (e: Exception) {
            HubLog.w(TAG, "mobile request failed: ${e.message}")
        }
    }

    /** Back on a Wi-Fi that answers: return to it. */
    @JvmStatic
    fun preferWifiIfReachable() {
        val cm = cm ?: return
        if (mobile == null) return
        val wifi = cm.activeNetwork ?: return
        val caps = cm.getNetworkCapabilities(wifi) ?: return
        if (!caps.hasTransport(NetworkCapabilities.TRANSPORT_WIFI)) return
        if (!reachable(wifi)) return
        cm.bindProcessToNetwork(null)
        mobile = null
        HubLog.i(TAG, "Wi-Fi reaches the site again")
    }

    private fun reachable(network: Network): Boolean {
        val url = HubConfig.remoteUrl().takeIf { it.isNotBlank() }?.trimEnd('/') + "/healthz"
        return try {
            val client = OkHttpClient.Builder()
                .socketFactory(network.socketFactory)
                .callTimeout(4, TimeUnit.SECONDS)
                .build()
            client.newCall(Request.Builder().url(url).build()).execute().use { it.isSuccessful }
        } catch (e: Exception) {
            false
        }
    }
}
