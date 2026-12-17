"""The suite runs on the fictional demo records, not on the scraped showcase."""

from backend.catalog import fixtures, plex_matches, posters

fixtures.PACK = "fixtures"
# Poster-language lookups run in background threads; a test must not reach TMDB through them.
posters.BACKGROUND = False
# Likewise the TMDB episode lists that Plex shows numbered by TheTVDB are matched through.
plex_matches.BACKGROUND = False
