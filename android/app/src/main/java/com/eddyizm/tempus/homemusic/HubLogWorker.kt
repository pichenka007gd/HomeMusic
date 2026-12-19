package com.eddyizm.tempus.homemusic

import android.content.Context
import androidx.work.Constraints
import androidx.work.ExistingPeriodicWorkPolicy
import androidx.work.ExistingWorkPolicy
import androidx.work.NetworkType
import androidx.work.OneTimeWorkRequestBuilder
import androidx.work.PeriodicWorkRequestBuilder
import androidx.work.WorkManager
import androidx.work.Worker
import androidx.work.WorkerParameters
import java.util.concurrent.TimeUnit

/**
 * Sends the app log to the Hub: once a day over unmetered Wi-Fi, and at once (any network) after an error or an
 * admin request. «Отправлять логи на сервер» off leaves the files on the phone.
 */
class HubLogWorker(context: Context, params: WorkerParameters) : Worker(context, params) {
    override fun doWork(): Result {
        HomeStatus.onSync("отправляю лог")
        return try {
            if (HubLogSender.send(applicationContext)) Result.success() else Result.retry()
        } finally {
            HomeStatus.syncDone()
        }
    }

    companion object {
        private const val WORK_DAILY = "homemusic_log_upload"
        private const val WORK_NOW = "homemusic_log_now"

        @JvmStatic
        fun schedule(context: Context) {
            val request = PeriodicWorkRequestBuilder<HubLogWorker>(1, TimeUnit.DAYS)
                .setConstraints(Constraints.Builder().setRequiredNetworkType(NetworkType.UNMETERED).build())
                .build()
            WorkManager.getInstance(context)
                .enqueueUniquePeriodicWork(WORK_DAILY, ExistingPeriodicWorkPolicy.KEEP, request)
        }

        /** [immediate]: an admin asked or an error appeared — go now; otherwise a burst is folded into one run. */
        @JvmStatic
        fun requestUpload(context: Context, immediate: Boolean = false) {
            if (!HubConfig.isEnabled()) return
            val request = OneTimeWorkRequestBuilder<HubLogWorker>()
                .setConstraints(Constraints.Builder().setRequiredNetworkType(NetworkType.CONNECTED).build())
                .apply { if (!immediate) setInitialDelay(60, TimeUnit.SECONDS) }
                .build()
            WorkManager.getInstance(context).enqueueUniqueWork(
                WORK_NOW, if (immediate) ExistingWorkPolicy.REPLACE else ExistingWorkPolicy.KEEP, request)
        }
    }
}
