
"""Gallery price sorting and piece dimensions."""
from dataclasses import dataclass
@dataclass
class Piece: title:str; price:float=None; height:float=None; width:float=None; unit:str="in"
def sort_by_price(pieces):
    priced=[p for p in pieces if p.price is not None]; unpriced=[p for p in pieces if p.price is None]
    return sorted(priced, key=lambda p: p.price)+unpriced
def size_line(piece):
    if piece.height is None or piece.width is None: return None
    return f"{piece.height} x {piece.width} {piece.unit}"
