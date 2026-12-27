package com.eddyizm.tempus.service;

import static androidx.media3.common.util.Assertions.checkNotNull;

import android.content.Context;

import androidx.annotation.Nullable;
import androidx.media3.common.MediaItem;
import androidx.media3.common.util.Log;
import androidx.media3.common.util.UnstableApi;
import androidx.media3.common.util.Util;
import androidx.media3.datasource.DataSource;
import androidx.media3.exoplayer.offline.Download;
import androidx.media3.exoplayer.offline.DownloadCursor;
import androidx.media3.exoplayer.offline.DownloadHelper;
import androidx.media3.exoplayer.offline.DownloadIndex;
import androidx.media3.exoplayer.offline.DownloadManager;
import androidx.media3.exoplayer.offline.DownloadRequest;
import androidx.media3.exoplayer.offline.DownloadService;

import com.eddyizm.tempus.repository.DownloadRepository;
import com.eddyizm.tempus.homemusic.LocalServers;
import com.eddyizm.tempus.util.DownloadUtil;
import com.eddyizm.tempus.util.MusicUtil;

import java.io.IOException;
import java.util.Arrays;
import java.util.List;
import java.util.Set;
import java.util.concurrent.ConcurrentHashMap;

@UnstableApi
public class DownloaderManager {
    private static final String TAG = "DownloaderManager";
    private static final byte[] AUTOMATIC_DOWNLOAD = Util.getUtf8Bytes("\u0000homemusic:automatic");

    private final Context context;
    private final DataSource.Factory dataSourceFactory;
    private final DownloadIndex downloadIndex;

    private static final ConcurrentHashMap<String, Download> downloads = new ConcurrentHashMap<>();
    private static final Set<String> requested = ConcurrentHashMap.newKeySet();

    public DownloaderManager(Context context, DataSource.Factory dataSourceFactory, DownloadManager downloadManager) {
        this.context = context.getApplicationContext();
        this.dataSourceFactory = dataSourceFactory;

        downloadIndex = downloadManager.getDownloadIndex();

        loadDownloads();
    }

    static byte[] requestData(String mediaId, boolean automatic) {
        return automatic ? AUTOMATIC_DOWNLOAD.clone() : Util.getUtf8Bytes(mediaId);
    }

    static boolean isAutomatic(byte[] requestData) {
        return Arrays.equals(requestData, AUTOMATIC_DOWNLOAD);
    }

    private DownloadRequest buildDownloadRequest(MediaItem mediaItem, boolean automatic) {
        return DownloadHelper
                .forMediaItem(
                        context,
                        mediaItem,
                        DownloadUtil.buildRenderersFactory(context, false),
                        dataSourceFactory)
                .getDownloadRequest(requestData(checkNotNull(mediaItem.mediaId), automatic))
                .copyWithId(mediaItem.mediaId);
    }

    public boolean isDownloaded(String mediaId) {
        Integer state = getDownloadState(mediaId);
        return state != null && state == Download.STATE_COMPLETED;
    }

    /** HomeMusic: the state of the song's download ({@code Download.STATE_*}), null when there is none. */
    @Nullable
    public Integer getDownloadState(String mediaId) {
        @Nullable Download download = downloads.get(mediaId);
        return download != null && LocalServers.currentDownload(download.request.uri.toString()) ? download.state : null;
    }

    public boolean isDownloaded(MediaItem mediaItem) {
        return isDownloaded(mediaItem.mediaId);
    }

    public boolean areDownloaded(List<MediaItem> mediaItems) {
        return mediaItems.stream().anyMatch(this::isDownloaded);
    }

    public boolean isRequested(String mediaId) {
        Download download = downloads.get(mediaId);
        return requested.contains(mediaId) || (download != null && (download.state == Download.STATE_QUEUED
                || download.state == Download.STATE_DOWNLOADING || download.state == Download.STATE_RESTARTING));
    }

    public boolean download(MediaItem mediaItem, com.eddyizm.tempus.model.Download download) {
        return download(mediaItem, download, false);
    }

    public boolean download(MediaItem mediaItem, com.eddyizm.tempus.model.Download download, boolean automatic) {
        MusicUtil.applyTranscodedDownloadMetadata(download);
        download.setDownloadUri(mediaItem.requestMetadata.mediaUri.toString());
        // Marked before the send so a completion racing this call cannot leave the id behind.
        DownloadRequest request = buildDownloadRequest(mediaItem, automatic);
        requested.add(mediaItem.mediaId);
        downloads.computeIfPresent(mediaItem.mediaId, (key, old) -> old.state == Download.STATE_FAILED ? null : old);
        try {
            DownloadService.sendAddDownload(context, DownloaderService.class, request, false);
        } catch (IllegalStateException e) {
            requested.remove(mediaItem.mediaId);
            Log.w(TAG, "Download service not started for " + mediaItem.mediaId, e);
            return false;
        }
        insertDatabase(download);
        return true;
    }

    public int download(List<MediaItem> mediaItems, List<com.eddyizm.tempus.model.Download> downloads) {
        return download(mediaItems, downloads, false);
    }

    public int download(List<MediaItem> mediaItems, List<com.eddyizm.tempus.model.Download> downloads, boolean automatic) {
        int sent = 0;
        for (int counter = 0; counter < mediaItems.size(); counter++) {
            if (download(mediaItems.get(counter), downloads.get(counter), automatic)) sent++;
        }
        return sent;
    }

    public void remove(MediaItem mediaItem, com.eddyizm.tempus.model.Download download) {
        DownloadService.sendRemoveDownload(context, DownloaderService.class, mediaItem.mediaId, false);
        deleteDatabase(download.getId());
        downloads.remove(download.getId());
    }

    public void remove(List<MediaItem> mediaItems, List<com.eddyizm.tempus.model.Download> downloads) {
        for (int counter = 0; counter < mediaItems.size(); counter++) {
            remove(mediaItems.get(counter), downloads.get(counter));
        }
    }

    public void removeAll() {
        DownloadService.sendRemoveAllDownloads(context, DownloaderService.class, false);
        deleteAllDatabase();
        DownloadUtil.eraseDownloadFolder(context);
    }

    private void loadDownloads() {
        try (DownloadCursor loadedDownloads = downloadIndex.getDownloads()) {
            while (loadedDownloads.moveToNext()) {
                Download download = loadedDownloads.getDownload();
                downloads.put(download.request.id, download);
            }
        } catch (IOException e) {
            Log.w(TAG, "Failed to query downloads", e);
        }
    }

    public static String getDownloadNotificationMessage(String id) {
        com.eddyizm.tempus.model.Download download = getDownloadRepository().getDownload(id);
        return download != null ? download.getTitle() : null;
    }

    public static void updateRequestDownload(Download download) {
        downloads.put(download.request.id, download);
        if (download.state == Download.STATE_COMPLETED) updateDatabase(download.request.id);
        if (download.state == Download.STATE_COMPLETED || download.state == Download.STATE_FAILED) {
            requested.remove(download.request.id);
        }
    }

    public static void removeRequestDownload(Download download) {
        if (LocalServers.currentDownload(download.request.uri.toString())) {
            com.eddyizm.tempus.homemusic.FlacOffline.remove(download.request.id);
        }
        deleteDatabase(download.request.id);
        downloads.remove(download.request.id);
        requested.remove(download.request.id);
    }

    private static DownloadRepository getDownloadRepository() {
        return new DownloadRepository();
    }

    public long storedBytes() {
        long total = 0;
        for (Download d : downloads.values()) {
            if (LocalServers.currentDownload(d.request.uri.toString())) total += d.getBytesDownloaded();
        }
        return total;
    }

    public boolean automatic(String id) {
        Download d = downloads.get(id);
        return d != null && isAutomatic(d.request.data) && LocalServers.currentDownload(d.request.uri.toString());
    }

    private static void insertDatabase(com.eddyizm.tempus.model.Download download) {
        getDownloadRepository().insert(download);
    }

    private static void deleteDatabase(String id) {
        getDownloadRepository().delete(id);
    }

    private static void deleteAllDatabase() {
        getDownloadRepository().deleteAll();
    }

    private static void updateDatabase(String id) {
        getDownloadRepository().update(id);
    }
}
