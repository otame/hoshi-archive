"""The suite runs on the fictional demo records, not on the scraped showcase."""

from backend.catalog import fixtures, posters

fixtures.PACK = "fixtures"
# Poster-language lookups run in background threads; a test must not reach TMDB through them.
posters.BACKGROUND = False
