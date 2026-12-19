package com.eddyizm.tempus.homemusic

import android.content.Context
import android.os.Build
import com.eddyizm.tempus.BuildConfig
import com.eddyizm.tempus.util.Preferences
import com.google.gson.reflect.TypeToken

/** Sends the unsent tail of the app log: daily, right after an error, or when the admin asks for it. */
object HubLogSender {
    private val MAP = object : TypeToken<Map<String, Any?>>() {}.type

    /** One pass over the log files; false when the Hub did not take the tail (it is retried later). */
    @JvmStatic
    fun send(context: Context): Boolean {
        // the worker may be the first thing to run in a fresh process
        HubLog.install(context.applicationContext)
        if (!HubConfig.isEnabled() || !Preferences.isLogUploadEnabled()) return true
        val request = runCatching { HubClient.logRequest() }.getOrNull()
        val batches = HubLog.batches()
        val entries = ArrayList<Map<String, Any?>>()
        for (batch in batches) {
            for (line in batch.text.lineSequence()) {
                if (line.isBlank()) continue
                runCatching { HubClient.gson.fromJson<Map<String, Any?>>(line, MAP) }.getOrNull()?.let { entries += it }
            }
        }
        if (entries.isEmpty() && request == null) return true
        return try {
            HubClient.postAppLogs("${Build.MANUFACTURER} ${Build.MODEL}", BuildConfig.VERSION_NAME, entries, request)
            batches.forEach { HubLog.markSent(it.name, it.end) }
            true
        } catch (e: Exception) {
            HubLog.w("HubLogSender", "upload failed: ${e.message}")
            false
        }
    }
}
