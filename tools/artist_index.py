"""Build a gallery artist index from artwork records."""
from dataclasses import dataclass
@dataclass
class Artwork:
    title: str
    artist: str
    year: int
    medium: str = ""
def build_index(artworks):
    """Return {artist: [artworks sorted by year then title]} with artists sorted by name."""
    index = {}
    for art in artworks:
        index.setdefault(str(art.artist), []).append(art)
    return {artist: sorted(works, key=lambda a: (a.year, a.title.lower()))
            for artist, works in sorted(index.items(), key=lambda kv: kv[0].lower())}
def artist_counts(artworks):
    counts = {}
    for art in artworks:
        counts[art.artist] = counts.get(art.artist, 0) + 1
    return dict(sorted(counts.items(), key=lambda kv: (-kv[1], kv[0].lower())))
def most_prolific(artworks):
    counts = artist_counts(artworks)
    return next(iter(counts.items())) if counts else None
def works_in_range(artworks, start_year, end_year):
    return sorted((a for a in artworks if start_year <= a.year <= end_year),
                  key=lambda a: (a.year, a.title.lower()))
