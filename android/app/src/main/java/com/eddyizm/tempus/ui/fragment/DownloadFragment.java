package com.eddyizm.tempus.ui.fragment;

import android.content.ComponentName;
import android.os.Bundle;
import android.text.Editable;
import android.text.TextWatcher;
import android.view.LayoutInflater;
import android.view.View;
import android.view.ViewGroup;
import android.widget.PopupMenu;

import androidx.activity.OnBackPressedCallback;
import androidx.annotation.NonNull;
import androidx.annotation.Nullable;
import androidx.fragment.app.Fragment;
import androidx.lifecycle.ViewModelProvider;
import androidx.media3.common.util.UnstableApi;
import androidx.media3.session.MediaBrowser;
import androidx.media3.session.SessionToken;
import androidx.navigation.Navigation;
import androidx.recyclerview.widget.LinearLayoutManager;

import com.eddyizm.tempus.R;
import com.eddyizm.tempus.databinding.FragmentDownloadBinding;
import com.eddyizm.tempus.homemusic.LocalSearch;
import com.eddyizm.tempus.interfaces.ClickCallback;
import com.eddyizm.tempus.model.DownloadStack;
import com.eddyizm.tempus.navigation.NavigationController;
import com.eddyizm.tempus.service.MediaManager;
import com.eddyizm.tempus.service.MediaService;
import com.eddyizm.tempus.subsonic.models.Child;
import com.eddyizm.tempus.ui.activity.MainActivity;
import com.eddyizm.tempus.ui.adapter.DownloadHorizontalAdapter;
import com.eddyizm.tempus.util.Constants;
import com.eddyizm.tempus.util.ExternalAudioReader;
import com.eddyizm.tempus.util.Preferences;
import com.eddyizm.tempus.viewmodel.DownloadViewModel;
import com.google.android.material.appbar.MaterialToolbar;
import com.google.common.util.concurrent.ListenableFuture;

import android.content.Intent;
import android.app.Activity;
import android.net.Uri;
import android.widget.Toast;

import java.util.ArrayList;
import java.util.Collections;
import java.util.List;
import java.util.Objects;

@UnstableApi
public class DownloadFragment extends Fragment implements ClickCallback {
    private static final String TAG = "DownloadFragment";
    private static final int REQUEST_CODE_PICK_DIRECTORY = 1002;

    private FragmentDownloadBinding bind;
    private MainActivity activity;
    private NavigationController navigationController;

    private DownloadViewModel downloadViewModel;

    private DownloadHorizontalAdapter downloadHorizontalAdapter;

    private ListenableFuture<MediaBrowser> mediaBrowserListenableFuture;

    private MaterialToolbar materialToolbar;

    /** The files on the phone, the source of the downloads list and of its search. */
    private List<Child> downloadedSongs = Collections.emptyList();

    @Nullable
    @Override
    public View onCreateView(@NonNull LayoutInflater inflater, @Nullable ViewGroup container, @Nullable Bundle savedInstanceState) {
        activity = (MainActivity) getActivity();
        navigationController = activity.getNavigationController();

        bind = FragmentDownloadBinding.inflate(inflater, container, false);
        View view = bind.getRoot();
        downloadViewModel = new ViewModelProvider(requireActivity()).get(DownloadViewModel.class);

        return view;
    }

    @Override
    public void onViewCreated(@NonNull View view, @Nullable Bundle savedInstanceState) {
        super.onViewCreated(view, savedInstanceState);

        initAppBar();
        initDownloadedView();
    }

    @Override
    public void onStart() {
        super.onStart();

        initializeMediaBrowser();
        activity.toggleBottomNavigationBarVisibilityOnOrientationChange();
        activity.setBottomSheetVisibility(true);
    }

    @Override
    public void onStop() {
        releaseMediaBrowser();
        super.onStop();
    }

    @Override
    public void onDestroyView() {
        super.onDestroyView();
        bind = null;
    }

    private void initAppBar() {
        materialToolbar = bind.getRoot().findViewById(R.id.toolbar);

        activity.setSupportActionBar(materialToolbar);
        navigationController.setHamburgerMenuForLandscape(activity, materialToolbar);

        Objects.requireNonNull(materialToolbar.getOverflowIcon()).setTint(requireContext().getResources().getColor(R.color.titleTextColor, null));
    }

    private void initDownloadedView() {
        bind.downloadedRecyclerView.setHasFixedSize(true);

        downloadHorizontalAdapter = new DownloadHorizontalAdapter(this);
        bind.downloadedRecyclerView.setAdapter(downloadHorizontalAdapter);

        downloadViewModel.getDownloadedTracks(getViewLifecycleOwner()).observe(getViewLifecycleOwner(), songs -> {
            if (songs != null && bind != null) {
                downloadedSongs = songs;
                if (songs.isEmpty()) {
                    bind.emptyDownloadLayout.setVisibility(View.VISIBLE);
                    bind.downloadDownloadedSector.setVisibility(View.GONE);
                    bind.downloadedGroupByImageView.setVisibility(View.GONE);
                    bind.downloadSearchView.setVisibility(View.GONE);
                } else {
                    bind.emptyDownloadLayout.setVisibility(View.GONE);
                    bind.downloadDownloadedSector.setVisibility(View.VISIBLE);
                    bind.downloadedGroupByImageView.setVisibility(View.VISIBLE);
                    bind.downloadSearchView.setVisibility(View.VISIBLE);
                    renderDownloads();
                }
                bind.loadingProgressBar.setVisibility(View.GONE);
            }
        });

        downloadViewModel.getViewStack().observe(getViewLifecycleOwner(), stack -> renderDownloads());

        bind.downloadSearchView.addTextChangedListener(new TextWatcher() {
            @Override
            public void beforeTextChanged(CharSequence s, int start, int count, int after) {
            }

            @Override
            public void onTextChanged(CharSequence s, int start, int before, int count) {
            }

            @Override
            public void afterTextChanged(Editable s) {
                renderDownloads();
            }
        });

        downloadViewModel.getRefreshResult().observe(getViewLifecycleOwner(), count -> {
            if (count == null || bind == null) {
                return;
            }

            if (count == -1) {
                Toast.makeText(requireContext(), R.string.download_refresh_no_directory, Toast.LENGTH_SHORT).show();
            } else if (count == 0) {
                Toast.makeText(requireContext(), R.string.download_refresh_no_changes, Toast.LENGTH_SHORT).show();
            } else {
                Toast.makeText(
                        requireContext(),
                        getResources().getQuantityString(R.plurals.download_refresh_removed, count, count),
                        Toast.LENGTH_SHORT
                ).show();
            }
        });

        bind.downloadedGroupByImageView.setOnClickListener(view -> showPopupMenu(view, R.menu.download_popup_menu));
        bind.downloadedGoBackImageView.setOnClickListener(view -> downloadViewModel.popViewStack());
        bind.downloadedRefreshImageView.setOnClickListener(view -> downloadViewModel.refreshExternalDownloads());
        requireActivity().getOnBackPressedDispatcher().addCallback(getViewLifecycleOwner(), new OnBackPressedCallback(true) {
            @Override
            public void handleOnBackPressed() {
                // the search is a layer above the current level: back clears it first
                if (requireActivity() instanceof com.eddyizm.tempus.ui.activity.MainActivity main && main.isBottomSheetExpanded()) {
                    main.collapseBottomSheetDelayed();
                    return;
                }
                if (bind != null && bind.downloadSearchView.getText() != null && bind.downloadSearchView.getText().length() > 0) {
                    bind.downloadSearchView.setText("");
                    android.view.inputmethod.InputMethodManager imm = (android.view.inputmethod.InputMethodManager)
                            requireContext().getSystemService(android.content.Context.INPUT_METHOD_SERVICE);
                    if (imm != null) imm.hideSoftInputFromWindow(bind.downloadSearchView.getWindowToken(), 0);
                    return;
                }
                ArrayList<DownloadStack> stack = downloadViewModel.getViewStack().getValue();
                if (stack != null && stack.size() > 1) {
                    downloadViewModel.popViewStack();
                } else {
                    activity.navController.navigateUp();
                }
            }
        });
    }

    /** The list of the current level, or the flat list of the answer to the search in the downloads page. */
    private void renderDownloads() {
        if (bind == null) return;
        String query = bind.downloadSearchView.getText() == null ? "" : bind.downloadSearchView.getText().toString().trim();
        if (!query.isEmpty()) {
            List<Child> found = LocalSearch.filter(downloadedSongs, query);
            downloadHorizontalAdapter.setItems(Constants.DOWNLOAD_TYPE_TRACK, Constants.DOWNLOAD_TYPE_TRACK, null, found);
            bind.downloadedGoBackImageView.setVisibility(View.GONE);
            setupShuffleButton();
            return;
        }
        ArrayList<DownloadStack> stack = downloadViewModel.getViewStack().getValue();
        if (stack == null || stack.isEmpty()) return;
        bind.downloadedRecyclerView.setLayoutManager(new LinearLayoutManager(requireContext()));

        DownloadStack lastLevel = stack.get(stack.size() - 1);
        switch (lastLevel.getId()) {
            case Constants.DOWNLOAD_TYPE_ARTIST:
                downloadHorizontalAdapter.setItems(Constants.DOWNLOAD_TYPE_ALBUM, lastLevel.getId(), lastLevel.getView(), downloadedSongs);
                break;
            case Constants.DOWNLOAD_TYPE_TRACK:
            case Constants.DOWNLOAD_TYPE_ALBUM:
            case Constants.DOWNLOAD_TYPE_GENRE:
            case Constants.DOWNLOAD_TYPE_YEAR:
            case Constants.DOWNLOAD_TYPE_PLAYLIST:
            default:
                downloadHorizontalAdapter.setItems(Constants.DOWNLOAD_TYPE_TRACK, lastLevel.getId(), lastLevel.getView(), downloadedSongs);
                break;
        }

        bind.downloadedGoBackImageView.setVisibility(stack.size() > 1 ? View.VISIBLE : View.GONE);

        setupShuffleButton();
    }

    private void setupShuffleButton() {
        bind.shuffleDownloadedTextViewClickable.setOnClickListener(view -> {
            List<Child> songs = downloadHorizontalAdapter.getShuffling();

            if (songs != null && !songs.isEmpty()) {
                Collections.shuffle(songs);
                MediaManager.startQueue(mediaBrowserListenableFuture, songs, 0);
                activity.setBottomSheetInPeek(true);
            }
        });
    }

    private void showPopupMenu(View view, int menuResource) {
        PopupMenu popup = new PopupMenu(requireContext(), view);
        popup.getMenuInflater().inflate(menuResource, popup.getMenu());

        popup.setOnMenuItemClickListener(menuItem -> {
            if (menuItem.getItemId() == R.id.menu_download_group_by_track) {
                return setDownloadViewModel(Constants.DOWNLOAD_TYPE_TRACK);
            }

            if (menuItem.getItemId() == R.id.menu_download_group_by_album) {
                return setDownloadViewModel(Constants.DOWNLOAD_TYPE_ALBUM);
            }

            if (menuItem.getItemId() == R.id.menu_download_group_by_artist) {
                return setDownloadViewModel(Constants.DOWNLOAD_TYPE_ARTIST);
            }

            if (menuItem.getItemId() == R.id.menu_download_group_by_genre) {
                return setDownloadViewModel(Constants.DOWNLOAD_TYPE_GENRE);
            }

            if (menuItem.getItemId() == R.id.menu_download_group_by_year) {
                return setDownloadViewModel(Constants.DOWNLOAD_TYPE_YEAR);
            }

            if (menuItem.getItemId() == R.id.menu_download_group_by_playlist) {
                return setDownloadViewModel(Constants.DOWNLOAD_TYPE_PLAYLIST);
            }

            if (menuItem.getItemId() == R.id.menu_download_set_directory) {
                Intent intent = new Intent(Intent.ACTION_OPEN_DOCUMENT_TREE);
                startActivityForResult(intent, REQUEST_CODE_PICK_DIRECTORY);
                return true;
            }

            return false;
        });
        popup.show();
    }

    private boolean setDownloadViewModel(String downloadType) {
        downloadViewModel.initViewStack(new DownloadStack(downloadType, null));
        Preferences.setDefaultDownloadViewType(downloadType);
        return true;
    }

    private void initializeMediaBrowser() {
        mediaBrowserListenableFuture = new MediaBrowser.Builder(requireContext(), new SessionToken(requireContext(), new ComponentName(requireContext(), MediaService.class))).buildAsync();
    }

    private void releaseMediaBrowser() {
        MediaBrowser.releaseFuture(mediaBrowserListenableFuture);
    }

    @Override
    public void onYearClick(Bundle bundle) {
        downloadViewModel.pushViewStack(new DownloadStack(Constants.DOWNLOAD_TYPE_YEAR, bundle.getString(Constants.DOWNLOAD_TYPE_YEAR)));
    }

    @Override
    public void onGenreClick(Bundle bundle) {
        downloadViewModel.pushViewStack(new DownloadStack(Constants.DOWNLOAD_TYPE_GENRE, bundle.getString(Constants.DOWNLOAD_TYPE_GENRE)));
    }

    @Override
    public void onArtistClick(Bundle bundle) {
        downloadViewModel.pushViewStack(new DownloadStack(Constants.DOWNLOAD_TYPE_ARTIST, bundle.getString(Constants.DOWNLOAD_TYPE_ARTIST)));
    }

    @Override
    public void onAlbumClick(Bundle bundle) {
        downloadViewModel.pushViewStack(new DownloadStack(Constants.DOWNLOAD_TYPE_ALBUM, bundle.getString(Constants.DOWNLOAD_TYPE_ALBUM)));
    }

    @Override
    public void onPlaylistClick(Bundle bundle) {
        downloadViewModel.pushViewStack(new DownloadStack(Constants.DOWNLOAD_TYPE_PLAYLIST, bundle.getString(Constants.DOWNLOAD_TYPE_PLAYLIST)));
    }

    @Override
    public void onMediaClick(Bundle bundle) {
        MediaManager.startQueue(mediaBrowserListenableFuture, bundle.getParcelableArrayList(Constants.TRACKS_OBJECT), bundle.getInt(Constants.ITEM_POSITION));
        activity.setBottomSheetInPeek(true);
    }

    @Override
    public void onMediaLongClick(Bundle bundle) {
        Navigation.findNavController(requireView()).navigate(R.id.songBottomSheetDialog, bundle);
    }

    @Override
    public void onDownloadGroupLongClick(Bundle bundle) {
        Navigation.findNavController(requireView()).navigate(R.id.downloadBottomSheetDialog, bundle);
    }

    @Override
    public void onActivityResult(int requestCode, int resultCode, Intent data) {
        super.onActivityResult(requestCode, resultCode, data);
        if (requestCode == REQUEST_CODE_PICK_DIRECTORY && resultCode == Activity.RESULT_OK) {
            Uri uri = data.getData();
            if (uri != null) {
                requireContext().getContentResolver().takePersistableUriPermission(
                        uri,
                        Intent.FLAG_GRANT_READ_URI_PERMISSION | Intent.FLAG_GRANT_WRITE_URI_PERMISSION
                );
                Preferences.setDownloadDirectoryUri(uri.toString());
                ExternalAudioReader.refreshCache();
                Toast.makeText(requireContext(), "Download directory set", Toast.LENGTH_SHORT).show();
            }
        }
    }
}
