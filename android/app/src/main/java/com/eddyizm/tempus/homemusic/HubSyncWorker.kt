package com.eddyizm.tempus.homemusic

import android.content.Context
import androidx.work.Constraints
import androidx.work.ExistingPeriodicWorkPolicy
import androidx.work.NetworkType
import androidx.work.PeriodicWorkRequestBuilder
import androidx.work.WorkManager
import androidx.work.Worker
import androidx.work.WorkerParameters
import java.util.concurrent.TimeUnit

/** Background poll of the Hub (every 15 minutes, the WorkManager minimum) for finished downloads; sends waiting listening events. */
class HubSyncWorker(context: Context, params: WorkerParameters) : Worker(context, params) {
    override fun doWork(): Result {
        HomeStatus.onSync("загрузки, лайки, лог")
        try {
            try {
                HubNotifier.check(applicationContext)
            } catch (e: Exception) {
                // Offline or Hub down: the next period tries again.
                HubLog.d(TAG, "Hub check failed: ${e.message}")
            }
            // listening events that could not go yet (offline): again now
            runCatching { HubPlays.flushNow() }.onFailure { HubLog.d(TAG, "Play events: ${it.message}") }
            CatalogFavorites.flushNow()
            FlacOffline.schedule(applicationContext)
            // the admin may have asked for this phone's log while the event stream was not open
            runCatching { if (HubClient.logRequest() != null) HubLogWorker.requestUpload(applicationContext, immediate = true) }
                .onFailure { HubLog.d(TAG, "Log request: ${it.message}") }
        } finally {
            HomeStatus.syncDone()
        }
        return Result.success()
    }

    companion object {
        private const val TAG = "HubSyncWorker"
        private const val WORK_NAME = "homemusic_hub_sync"

        @JvmStatic
        fun schedule(context: Context) {
            val request = PeriodicWorkRequestBuilder<HubSyncWorker>(15, TimeUnit.MINUTES)
                .setConstraints(Constraints.Builder().setRequiredNetworkType(NetworkType.CONNECTED).build())
                .build()
            WorkManager.getInstance(context)
                .enqueueUniquePeriodicWork(WORK_NAME, ExistingPeriodicWorkPolicy.KEEP, request)
        }

        @JvmStatic
        fun cancel(context: Context) {
            WorkManager.getInstance(context).cancelUniqueWork(WORK_NAME)
        }
    }
}
