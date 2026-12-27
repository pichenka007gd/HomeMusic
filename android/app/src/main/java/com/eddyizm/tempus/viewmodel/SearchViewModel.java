package com.eddyizm.tempus.viewmodel;

import android.app.Application;

import androidx.annotation.NonNull;
import androidx.lifecycle.AndroidViewModel;
import androidx.lifecycle.LiveData;
import androidx.media3.common.util.UnstableApi;

import com.eddyizm.tempus.model.RecentSearch;
import com.eddyizm.tempus.repository.SearchingRepository;
import com.eddyizm.tempus.subsonic.models.SearchResult2;
import com.eddyizm.tempus.subsonic.models.SearchResult3;
import com.eddyizm.tempus.subsonic.models.Child;
import com.eddyizm.tempus.homemusic.HubConfig;
import com.eddyizm.tempus.util.Preferences;

import java.util.ArrayList;
import java.util.List;

public class SearchViewModel extends AndroidViewModel {
    private static final String TAG = "SearchViewModel";

    private String query = "";

    private final SearchingRepository searchingRepository;

    public SearchViewModel(@NonNull Application application) {
        super(application);

        searchingRepository = new SearchingRepository();
    }

    public String getQuery() {
        return query;
    }

    public void setQuery(String query) {
        this.query = query;

        if (!query.isEmpty()) {
            insertNewSearch(query);
        }
    }

    public LiveData<SearchResult2> search2(String title) {
        return searchingRepository.search2(title);
    }

    @UnstableApi
    public LiveData<SearchResult3> search3(String title) {
        return searchingRepository.search3(title);
    }

    public LiveData<List<Child>> allSongs(String title) {
        return searchingRepository.allSongs(title);
    }

    private String historyPrefix() {
        return HubConfig.isEnabled() ? Preferences.getServer() + "\n" + Preferences.getUser() + "\n" : "";
    }

    public void insertNewSearch(String search) {
        searchingRepository.insert(new RecentSearch(historyPrefix() + search, System.currentTimeMillis()));
    }

    public void deleteRecentSearch(String search) {
        searchingRepository.delete(new RecentSearch(historyPrefix() + search, 0));
    }

    public LiveData<List<String>> getSearchSuggestion(String query) {
        return searchingRepository.getSuggestions(query);
    }

    public List<String> getRecentSearchSuggestion() {
        ArrayList<String> suggestions = new ArrayList<>();
        String prefix = historyPrefix();
        for (String saved : searchingRepository.getRecentSearchSuggestion()) {
            if (saved.startsWith(prefix)) suggestions.add(saved.substring(prefix.length()));
        }

        return suggestions;
    }
}
