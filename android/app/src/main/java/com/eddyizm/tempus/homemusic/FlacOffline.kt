package com.eddyizm.tempus.homemusic

import android.content.Context
import android.net.ConnectivityManager
import android.net.NetworkCapabilities
import android.net.Uri
import androidx.work.Constraints
import androidx.work.ExistingWorkPolicy
import androidx.work.NetworkType
import androidx.work.OneTimeWorkRequestBuilder
import androidx.work.WorkManager
import androidx.work.Worker
import androidx.work.WorkerParameters
import com.eddyizm.tempus.App
import com.eddyizm.tempus.database.AppDatabase
import com.eddyizm.tempus.repository.DownloadRepository
import com.eddyizm.tempus.util.Preferences
import java.io.File

class FlacOffline(context: Context, params: WorkerParameters) : Worker(context, params) {
    companion object {
        const val PREF = "homemusic_flac_wifi"
        private val safe = Regex("[a-zA-Z0-9_-]{1,64}")
        private fun enabled() = App.getInstance().preferences.getBoolean(PREF, true) && Preferences.getDownloadDirectoryUri() == null
        private fun folder(): File? {
            val server = Preferences.getServerId()?.takeIf(safe::matches) ?: return null
            return File(App.getContext().noBackupFilesDir, "flac/$server")
        }
        fun schedule(context: Context) {
            if (!HubConfig.isEnabled() || !enabled() || folder() == null) return
            val work = OneTimeWorkRequestBuilder<FlacOffline>().setConstraints(Constraints.Builder()
                .setRequiredNetworkType(NetworkType.UNMETERED).setRequiresStorageNotLow(true).build()).build()
            WorkManager.getInstance(context).enqueueUniqueWork(PREF, ExistingWorkPolicy.KEEP, work)
        }
        @JvmStatic fun local(id: String): Uri? {
            if (!HubConfig.isEnabled() || !enabled() || !safe.matches(id)) return null
            val file = File(folder() ?: return null, "$id.flac")
            return if (file.isFile) Uri.fromFile(file) else null
        }
        @JvmStatic fun remove(id: String) {
            if (HubConfig.isEnabled() && safe.matches(id)) folder()?.let { File(it, "$id.flac").delete() }
        }
        fun size() = folder()?.listFiles()?.filter { it.extension == "flac" }?.sumOf { it.length() } ?: 0L
    }

    override fun doWork(): Result {
        val account = CatalogFavorites.currentAccount() ?: return Result.success()
        val dir = folder() ?: return Result.success()
        val cm = applicationContext.getSystemService(ConnectivityManager::class.java)
        val wifi = cm.activeNetwork ?: return Result.success()
        fun active() = !isStopped && enabled() && dir == folder() && account == CatalogFavorites.currentAccount() &&
            cm.activeNetwork == wifi && !cm.isActiveNetworkMetered &&
            cm.getNetworkCapabilities(wifi)?.hasTransport(NetworkCapabilities.TRANSPORT_WIFI) == true
        if (!active()) return Result.success()
        val dao = AppDatabase.getInstance().downloadDao()
        val songs = DownloadRepository.currentDownloads(dao.getAllSync()).filter { safe.matches(it.id) }.associateBy { it.id }
        if (!active()) return Result.success()
        dir.listFiles()?.filter { it.extension == "part" || it.nameWithoutExtension !in songs }?.forEach { it.delete() }
        if (songs.isEmpty()) return Result.success()
        return try {
            check(dir.isDirectory || dir.mkdirs())
            val prefs = App.getInstance().preferences
            var count = 0
            HubClient.withAccountSession(account) {
                for (ids in songs.keys.chunked(500)) {
                    if (!active()) break
                    val available = HubClient.lossless(ids)
                    for (id in ids) {
                        if (!active()) break
                        val file = File(dir, "$id.flac")
                        val key = "flac:${dir.name}:$id"
                        val version = available[id]
                        if (version == null) {
                            if (file.exists() && file.delete()) prefs.edit().remove(key).apply()
                            continue
                        }
                        require(version.matches(Regex("[0-9]+-[0-9]+")))
                        val size = version.substringBefore('-').toLong()
                        if (file.length() == size && prefs.getString(key, null) == version) continue
                        if (size <= 4 || dir.usableSpace - size < MixOffline.MIN_FREE_BYTES || count >= 5) continue
                        val tmp = File(dir, "$id.part")
                        HomeStatus.onSync("FLAC: ${songs[id]?.title.orEmpty()}")
                        try {
                            HubClient.fetchFlac(wifi, id, version) { input ->
                                tmp.outputStream().use { out ->
                                    val buffer = ByteArray(65536)
                                    var written = 0L
                                    while (true) {
                                        val n = input.read(buffer)
                                        if (n < 0) break
                                        written += n
                                        check(written <= size && active())
                                        out.write(buffer, 0, n)
                                    }
                                }
                            }
                            check(tmp.length() == size && tmp.inputStream().use { it.readNBytesCompat() == "fLaC" })
                            if (active() && dao.getOne(id)?.downloadUri == songs[id]?.downloadUri) {
                                check(tmp.renameTo(file))
                                prefs.edit().putString(key, version).apply()
                                count++
                            }
                        } finally { tmp.delete() }
                    }
                }
            }
            Result.success()
        } catch (e: Exception) {
            HubLog.w("FlacOffline", "Обновление FLAC: ${e.message}")
            Result.failure()
        } finally { HomeStatus.syncDone() }
    }

    private fun java.io.InputStream.readNBytesCompat() = ByteArray(4).also { java.io.DataInputStream(this).readFully(it) }.decodeToString()
}
