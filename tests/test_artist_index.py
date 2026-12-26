import sys; sys.path.insert(0, "tools")
from artist_index import Artwork, build_index, artist_counts, most_prolific, works_in_range
W = [Artwork("Sun", "Rao", 2021), Artwork("Moon", "Rao", 2019), Artwork("Sea", "Kim", 2020)]
def test_index():
    idx = build_index(W)
    assert list(idx.keys()) == ["Kim", "Rao"]
    assert [a.title for a in idx["Rao"]] == ["Moon", "Sun"]
def test_counts_and_prolific():
    assert artist_counts(W) == {"Rao": 2, "Kim": 1}
    assert most_prolific(W) == ("Rao", 2)
    assert most_prolific([]) is None
def test_range():
    assert [a.title for a in works_in_range(W, 2020, 2021)] == ["Sea", "Sun"]
