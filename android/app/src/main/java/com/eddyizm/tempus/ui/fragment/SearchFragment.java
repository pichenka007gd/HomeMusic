package com.eddyizm.tempus.ui.fragment;

import android.content.ComponentName;
import android.os.Bundle;
import android.text.Editable;
import android.text.TextWatcher;
import android.view.LayoutInflater;
import android.view.View;
import android.view.ViewGroup;
import android.widget.ImageView;
import android.widget.TextView;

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
import com.eddyizm.tempus.databinding.FragmentSearchBinding;
import com.eddyizm.tempus.helper.recyclerview.CustomLinearSnapHelper;
import com.eddyizm.tempus.interfaces.ClickCallback;
import com.eddyizm.tempus.homemusic.HomeMusic;
import com.eddyizm.tempus.homemusic.LocalSearch;
import com.eddyizm.tempus.service.MediaManager;
import com.eddyizm.tempus.service.MediaService;
import com.eddyizm.tempus.subsonic.models.AlbumID3;
import com.eddyizm.tempus.subsonic.models.ArtistID3;
import com.eddyizm.tempus.subsonic.models.Child;
import com.eddyizm.tempus.subsonic.models.Playlist;
import com.eddyizm.tempus.ui.activity.MainActivity;
import com.eddyizm.tempus.ui.adapter.AlbumAdapter;
import com.eddyizm.tempus.ui.adapter.ArtistAdapter;
import com.eddyizm.tempus.ui.adapter.SongHorizontalAdapter;
import com.eddyizm.tempus.ui.adapter.PlaylistHorizontalAdapter;
import com.eddyizm.tempus.util.Constants;
import com.eddyizm.tempus.viewmodel.PlaybackViewModel;
import com.eddyizm.tempus.viewmodel.SearchViewModel;
import com.eddyizm.tempus.subsonic.models.PlaylistWithSongs;
import com.google.common.util.concurrent.ListenableFuture;

import java.util.ArrayList;
import java.util.Collections;
import java.util.LinkedHashMap;
import java.util.List;

@UnstableApi
public class SearchFragment extends Fragment implements ClickCallback {
    private static final String TAG = "SearchFragment";

    private FragmentSearchBinding bind;
    private MainActivity activity;
    private SearchViewModel searchViewModel;
    private PlaybackViewModel playbackViewModel;

    private ArtistAdapter artistAdapter;
    private AlbumAdapter albumAdapter;
    private SongHorizontalAdapter songHorizontalAdapter;
    private PlaylistHorizontalAdapter playlistHorizontalAdapter;

    private ListenableFuture<MediaBrowser> mediaBrowserListenableFuture;

    @Nullable
    @Override
    public View onCreateView(@NonNull LayoutInflater inflater, @Nullable ViewGroup container, @Nullable Bundle savedInstanceState) {
        activity = (MainActivity) getActivity();

        bind = FragmentSearchBinding.inflate(inflater, container, false);
        View view = bind.getRoot();
        searchViewModel = new ViewModelProvider(requireActivity()).get(SearchViewModel.class);
        playbackViewModel = new ViewModelProvider(requireActivity()).get(PlaybackViewModel.class);

        initSearchResultView();
        initSearchView();
        String previous = searchViewModel.getQuery();
        if (isQueryValid(previous)) {
            bind.searchBar.setText(previous);
            view.post(() -> { if (getView() == view) performSearch(previous); });
        } else inputFocus();

        return view;
    }

    @Override
    public void onStart() {
        super.onStart();
        initializeMediaBrowser();

        MediaManager.registerPlaybackObserver(mediaBrowserListenableFuture, playbackViewModel);
        observePlayback();
    }

    @Override
    public void onResume() {
        super.onResume();
        if (songHorizontalAdapter != null) setMediaBrowserListenableFuture();
    }

    @Override
    public void onStop() {
        releaseMediaBrowser();
        super.onStop();
    }

    @Override
    public void onDestroyView() {
        HomeMusic.main.removeCallbacks(serverTimeout);
        super.onDestroyView();
        bind = null;
    }

    private void initSearchResultView() {
        // Artists
        bind.searchResultArtistRecyclerView.setLayoutManager(new LinearLayoutManager(requireContext(), LinearLayoutManager.HORIZONTAL, false));
        bind.searchResultArtistRecyclerView.setHasFixedSize(true);

        artistAdapter = new ArtistAdapter(this, false, false);
        bind.searchResultArtistRecyclerView.setAdapter(artistAdapter);

        CustomLinearSnapHelper artistSnapHelper = new CustomLinearSnapHelper();
        artistSnapHelper.attachToRecyclerView(bind.searchResultArtistRecyclerView);

        // Albums
        bind.searchResultAlbumRecyclerView.setLayoutManager(new LinearLayoutManager(requireContext(), LinearLayoutManager.HORIZONTAL, false));
        bind.searchResultAlbumRecyclerView.setHasFixedSize(true);

        albumAdapter = new AlbumAdapter(this);
        bind.searchResultAlbumRecyclerView.setAdapter(albumAdapter);

        CustomLinearSnapHelper albumSnapHelper = new CustomLinearSnapHelper();
        albumSnapHelper.attachToRecyclerView(bind.searchResultAlbumRecyclerView);

        // Songs
        bind.searchResultTracksRecyclerView.setLayoutManager(new LinearLayoutManager(requireContext()));
        bind.searchResultTracksRecyclerView.setHasFixedSize(true);

        songHorizontalAdapter = new SongHorizontalAdapter(getViewLifecycleOwner(), this, true, false, null);
        setMediaBrowserListenableFuture();
        reapplyPlayback();

        bind.searchResultTracksRecyclerView.setAdapter(songHorizontalAdapter);

        bind.allsongsview.setLayoutManager(new LinearLayoutManager(requireContext()));
        bind.allsongsview.setHasFixedSize(true);

        playlistHorizontalAdapter = new PlaylistHorizontalAdapter(this);
        bind.allsongsview.setAdapter(playlistHorizontalAdapter);
    }

    private void initSearchView() {
        setRecentSuggestions();

        bind.searchView
                .getEditText()
                .setOnEditorActionListener((textView, actionId, keyEvent) -> {
                    String query = bind.searchView.getText().toString();

                    if (isQueryValid(query)) {
                        search(query);
                        return true;
                    }

                    return false;
                });

        bind.searchView
                .getEditText()
                .addTextChangedListener(new TextWatcher() {
                    @Override
                    public void beforeTextChanged(CharSequence charSequence, int start, int count, int after) {

                    }

                    @Override
                    public void onTextChanged(CharSequence charSequence, int start, int before, int count) {
                        if (charSequence.length() > 1) {
                            setSearchSuggestions(charSequence.toString());
                        } else {
                            setRecentSuggestions();
                        }
                    }

                    @Override
                    public void afterTextChanged(Editable editable) {

                    }
                });
    }

    public void setRecentSuggestions() {
        bind.searchViewSuggestionContainer.removeAllViews();

        for (String suggestion : searchViewModel.getRecentSearchSuggestion()) {
            View view = LayoutInflater.from(bind.searchViewSuggestionContainer.getContext()).inflate(R.layout.item_search_suggestion, bind.searchViewSuggestionContainer, false);

            ImageView leadingImageView = view.findViewById(R.id.search_suggestion_icon);
            TextView titleView = view.findViewById(R.id.search_suggestion_title);
            ImageView tailingImageView = view.findViewById(R.id.search_suggestion_delete_icon);

            leadingImageView.setImageDrawable(getResources().getDrawable(R.drawable.ic_history, null));
            titleView.setText(suggestion);

            view.setOnClickListener(v -> search(suggestion));

            tailingImageView.setOnClickListener(v -> {
                searchViewModel.deleteRecentSearch(suggestion);
                setRecentSuggestions();
            });

            bind.searchViewSuggestionContainer.addView(view);
        }
    }

    public void setSearchSuggestions(String query) {
        searchViewModel.getSearchSuggestion(query).observe(getViewLifecycleOwner(), suggestions -> {
            if (bind == null || !query.contentEquals(bind.searchView.getText())) return;
            bind.searchViewSuggestionContainer.removeAllViews();

            for (String suggestion : suggestions) {
                View view = LayoutInflater.from(bind.searchViewSuggestionContainer.getContext()).inflate(R.layout.item_search_suggestion, bind.searchViewSuggestionContainer, false);

                ImageView leadingImageView = view.findViewById(R.id.search_suggestion_icon);
                TextView titleView = view.findViewById(R.id.search_suggestion_title);
                ImageView tailingImageView = view.findViewById(R.id.search_suggestion_delete_icon);

                leadingImageView.setImageDrawable(getResources().getDrawable(R.drawable.ic_search, null));
                titleView.setText(suggestion);
                tailingImageView.setVisibility(View.GONE);

                view.setOnClickListener(v -> search(suggestion));

                bind.searchViewSuggestionContainer.addView(view);
            }
        });
    }

    public void search(String query) {
        searchViewModel.setQuery(query);
        bind.allSongs.setText(this.getView().getContext().getString(R.string.search_all_songs_loading));
        playlistHorizontalAdapter.setItems(Collections.emptyList());
        bind.searchBar.setText(query);
        bind.searchView.hide();
        performSearch(query);
    }

    public void updateUI(List<Playlist> allSongs) {
        if (allSongs != null && !allSongs.isEmpty()) {
            playlistHorizontalAdapter.setItems(allSongs);
            if (getView() != null && bind != null) {
                bind.allSongs.setText(this.getView().getContext().getString(R.string.search_all_songs_play, String.valueOf(allSongs.get(0).getName())));
            }
        } else {
            playlistHorizontalAdapter.setItems(Collections.emptyList());
        }
    }
    private int searchSequence = 0;
    private List<Child> fullSongs = Collections.emptyList();
    private List<Child> localSongs = Collections.emptyList();
    private List<AlbumID3> localAlbums = Collections.emptyList();
    private List<ArtistID3> localArtists = Collections.emptyList();
    private List<Child> serverSongs = Collections.emptyList();
    private List<AlbumID3> serverAlbums = Collections.emptyList();
    private List<ArtistID3> serverArtists = Collections.emptyList();
    private boolean serverAnswered = false;
    private final Runnable serverTimeout = new Runnable() {
        @Override
        public void run() {
            // The server did not answer in time: the local results stand and the "nothing found" panel may show.
            if (bind != null && !serverAnswered) {
                serverAnswered = true;
                renderCombined();
            }
        }
    };

    private void performSearch(String query) {
        final int sequence = ++searchSequence;
        fullSongs = Collections.emptyList();
        localSongs = Collections.emptyList();
        localAlbums = Collections.emptyList();
        localArtists = Collections.emptyList();
        serverSongs = Collections.emptyList();
        serverAlbums = Collections.emptyList();
        serverArtists = Collections.emptyList();
        serverAnswered = false;
        renderSearch(localSongs, localAlbums, localArtists, true);
        HomeMusic.main.removeCallbacks(serverTimeout);

        // The files on the phone answer at once — the search works offline; the server's results only add to them.
        HomeMusic.io.execute(() -> {
            LocalSearch.Result local = LocalSearch.search(query);
            HomeMusic.main.post(() -> {
                if (bind == null || sequence != searchSequence || !isAdded()) return;
                localSongs = local.songs;
                localAlbums = local.albums;
                localArtists = local.artists;
                renderCombined();
            });
        });

        searchViewModel.allSongs(query).observe(getViewLifecycleOwner(), songs -> {
            if (sequence != searchSequence || bind == null || songs.isEmpty()) return;
            fullSongs = songs;
            renderCombined();
        });
        searchViewModel.search3(query).observe(getViewLifecycleOwner(), result -> {
            if (sequence != searchSequence || bind == null) return;
            serverAnswered = true;
            HomeMusic.main.removeCallbacks(serverTimeout);
            serverSongs = result != null && result.getSongs() != null ? result.getSongs() : Collections.emptyList();
            serverAlbums = result != null && result.getAlbums() != null ? result.getAlbums() : Collections.emptyList();
            serverArtists = result != null && result.getArtists() != null ? result.getArtists() : Collections.emptyList();
            renderCombined();
        });

        HomeMusic.main.postDelayed(serverTimeout, 8000);
        bind.searchResultLayout.setVisibility(View.VISIBLE);
    }

    /** Local (the files on the phone) and server results together, in that order, without duplicates. */
    private void renderCombined() {
        if (bind == null) return;
        List<Child> songs = mergeById(localSongs, serverSongs.isEmpty() ? fullSongs.subList(0, Math.min(20, fullSongs.size())) : serverSongs);
        List<AlbumID3> albums = mergeAlbums(localAlbums, serverAlbums);
        List<ArtistID3> artists = mergeArtists(localArtists, serverArtists);
        renderSearch(songs, albums, artists, !serverAnswered);
        showPlayAll(fullSongs.isEmpty() ? songs : mergeById(localSongs, mergeById(fullSongs, serverSongs)));
    }

    /** Shows the sections that have something; [waiting] keeps the "nothing found" panel away while the server answers. */
    private void renderSearch(List<Child> songs, List<AlbumID3> albums, List<ArtistID3> artists, boolean waiting) {
        if (bind == null) return;
        int sections = 0;
        if (artists != null && !artists.isEmpty()) {
            bind.searchArtistSector.setVisibility(View.VISIBLE);
            artistAdapter.setItems(artists);
            sections++;
        } else {
            artistAdapter.setItems(Collections.emptyList());
            bind.searchArtistSector.setVisibility(View.GONE);
        }
        if (albums != null && !albums.isEmpty()) {
            bind.searchAlbumSector.setVisibility(View.VISIBLE);
            albumAdapter.setItems(albums);
            sections++;
        } else {
            albumAdapter.setItems(Collections.emptyList());
            bind.searchAlbumSector.setVisibility(View.GONE);
        }
        if (songs != null && !songs.isEmpty()) {
            bind.searchSongSector.setVisibility(View.VISIBLE);
            songHorizontalAdapter.setItems(songs);
            sections++;
        } else {
            songHorizontalAdapter.setItems(Collections.emptyList());
            bind.searchSongSector.setVisibility(View.GONE);
        }
        bind.emptyResponseContainer.setVisibility(sections == 0 && !waiting ? View.VISIBLE : View.GONE);
    }

    private void showPlayAll(List<Child> songs) {
        if (getView() == null || bind == null || songs == null || songs.isEmpty()) return;
        PlaylistWithSongs pws = new PlaylistWithSongs("allsongs", songs);
        pws.setName(getString(R.string.search_all_songs, String.valueOf(songs.size())));
        pws.setSongCount(songs.size());
        long duration = 0;
        for (Child song : songs) {
            if (song != null && song.getDuration() != null) duration += song.getDuration();
        }
        pws.setDuration(duration);
        List<Playlist> lpws = new ArrayList<>();
        lpws.add(pws);
        updateUI(lpws);
    }

    private static List<Child> mergeById(List<Child> local, List<Child> server) {
        LinkedHashMap<String, Child> merged = new LinkedHashMap<>();
        for (Child song : local) if (song != null && song.getId() != null) merged.put(song.getId(), song);
        if (server != null) for (Child song : server) if (song != null && song.getId() != null) merged.putIfAbsent(song.getId(), song);
        return new ArrayList<>(merged.values());
    }

    private static List<AlbumID3> mergeAlbums(List<AlbumID3> local, List<AlbumID3> server) {
        LinkedHashMap<String, AlbumID3> merged = new LinkedHashMap<>();
        for (AlbumID3 album : local) if (album != null && album.getId() != null) merged.put(album.getId(), album);
        if (server != null) for (AlbumID3 album : server) if (album != null && album.getId() != null) merged.putIfAbsent(album.getId(), album);
        return new ArrayList<>(merged.values());
    }

    private static List<ArtistID3> mergeArtists(List<ArtistID3> local, List<ArtistID3> server) {
        LinkedHashMap<String, ArtistID3> merged = new LinkedHashMap<>();
        for (ArtistID3 artist : local) if (artist != null && artist.getId() != null) merged.put(artist.getId(), artist);
        if (server != null) for (ArtistID3 artist : server) if (artist != null && artist.getId() != null) merged.putIfAbsent(artist.getId(), artist);
        return new ArrayList<>(merged.values());
    }

    private boolean isQueryValid(String query) {
        return !query.equals("") && query.trim().length() > 1;
    }

    private void inputFocus() {
        bind.searchView.show();
    }

    private void initializeMediaBrowser() {
        mediaBrowserListenableFuture = new MediaBrowser.Builder(requireContext(), new SessionToken(requireContext(), new ComponentName(requireContext(), MediaService.class))).buildAsync();
    }

    private void releaseMediaBrowser() {
        MediaBrowser.releaseFuture(mediaBrowserListenableFuture);
    }

    @Override
    public void onMediaClick(Bundle bundle) {
        MediaManager.startQueue(mediaBrowserListenableFuture, bundle.getParcelableArrayList(Constants.TRACKS_OBJECT), bundle.getInt(Constants.ITEM_POSITION));
        songHorizontalAdapter.notifyDataSetChanged();
        activity.setBottomSheetInPeek(true);
    }

    @Override
    public void onMediaLongClick(Bundle bundle) {
        Navigation.findNavController(requireView()).navigate(R.id.songBottomSheetDialog, bundle);
    }

    @Override
    public void onPlaylistClick(Bundle bundle) {
        PlaylistWithSongs playlistWithSongs = bundle.getParcelable(Constants.PLAYLIST_OBJECT);
        if (playlistWithSongs != null) {
            MediaManager.startQueue(mediaBrowserListenableFuture, playlistWithSongs.getEntries(), 0);
        }
    }

    @Override
    public void onPlaylistLongClick(Bundle bundle) {
        Navigation.findNavController(requireView()).navigate(R.id.playlistBottomSheetDialog, bundle);
    }

    @Override
    public void onAlbumClick(Bundle bundle) {
        Navigation.findNavController(requireView()).navigate(R.id.albumPageFragment, bundle);
    }

    @Override
    public void onAlbumLongClick(Bundle bundle) {
        Navigation.findNavController(requireView()).navigate(R.id.albumBottomSheetDialog, bundle);
    }

    @Override
    public void onArtistClick(Bundle bundle) {
        Navigation.findNavController(requireView()).navigate(R.id.artistPageFragment, bundle);
    }

    @Override
    public void onArtistLongClick(Bundle bundle) {
        Navigation.findNavController(requireView()).navigate(R.id.artistBottomSheetDialog, bundle);
    }

    private void observePlayback() {
        playbackViewModel.getCurrentSongId().observe(getViewLifecycleOwner(), id -> {
            if (songHorizontalAdapter != null) {
                Boolean playing = playbackViewModel.getIsPlaying().getValue();
                songHorizontalAdapter.setPlaybackState(id, playing != null && playing);
            }
        });
        playbackViewModel.getIsPlaying().observe(getViewLifecycleOwner(), playing -> {
            if (songHorizontalAdapter != null) {
                String id = playbackViewModel.getCurrentSongId().getValue();
                songHorizontalAdapter.setPlaybackState(id, playing != null && playing);
            }
        });
    }

    private void reapplyPlayback() {
        if (songHorizontalAdapter != null) {
            String id = playbackViewModel.getCurrentSongId().getValue();
            Boolean playing = playbackViewModel.getIsPlaying().getValue();
            songHorizontalAdapter.setPlaybackState(id, playing != null && playing);
        }
    }

    private void setMediaBrowserListenableFuture() {
        songHorizontalAdapter.setMediaBrowserListenableFuture(mediaBrowserListenableFuture);
    }
}
