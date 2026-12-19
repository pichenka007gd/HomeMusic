package com.eddyizm.tempus.homemusic

import android.content.Context
import android.os.Build
import android.util.Log
import androidx.work.Constraints
import androidx.work.ExistingPeriodicWorkPolicy
import androidx.work.NetworkType
import androidx.work.PeriodicWorkRequestBuilder
import androidx.work.WorkManager
import androidx.work.Worker
import androidx.work.WorkerParameters
import com.eddyizm.tempus.BuildConfig
import com.eddyizm.tempus.util.Preferences
import com.google.gson.reflect.TypeToken
import java.util.concurrent.TimeUnit

/**
 * Once a day, on unmetered Wi-Fi, sends the app log's unsent tail to the Hub. The local files stay a week either
 * way; «Отправлять логи на сервер» off keeps them on the phone only.
 */
class HubLogWorker(context: Context, params: WorkerParameters) : Worker(context, params) {
    override fun doWork(): Result {
        if (!HubConfig.isEnabled() || !Preferences.isLogUploadEnabled()) return Result.success()
        val batches = HubLog.batches()
        if (batches.isEmpty()) return Result.success()
        val entries = ArrayList<Map<String, Any?>>()
        for (batch in batches) {
            for (line in batch.text.lineSequence()) {
                if (line.isBlank()) continue
                runCatching { HubClient.gson.fromJson<Map<String, Any?>>(line, MAP) }.getOrNull()?.let { entries += it }
            }
        }
        if (entries.isEmpty()) {
            batches.forEach { HubLog.markSent(it.name, it.end) }
            return Result.success()
        }
        return try {
            HubClient.postAppLogs("${Build.MANUFACTURER} ${Build.MODEL}", BuildConfig.VERSION_NAME, entries)
            batches.forEach { HubLog.markSent(it.name, it.end) }
            Result.success()
        } catch (e: Exception) {
            Log.d(TAG, "upload failed: ${e.message}")
            Result.retry()
        }
    }

    companion object {
        private const val TAG = "HubLogWorker"
        private const val WORK_NAME = "homemusic_log_upload"
        private val MAP = object : TypeToken<Map<String, Any?>>() {}.type

        @JvmStatic
        fun schedule(context: Context) {
            val request = PeriodicWorkRequestBuilder<HubLogWorker>(1, TimeUnit.DAYS)
                .setConstraints(Constraints.Builder().setRequiredNetworkType(NetworkType.UNMETERED).build())
                .build()
            WorkManager.getInstance(context)
                .enqueueUniquePeriodicWork(WORK_NAME, ExistingPeriodicWorkPolicy.KEEP, request)
        }
    }
}
