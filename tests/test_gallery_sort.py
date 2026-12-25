
import unittest,sys; sys.path.insert(0,"tools")
from gallery_sort import Piece, sort_by_price, size_line
class T(unittest.TestCase):
 def test_sort_unpriced_last(self):
  ps=[Piece("b",None),Piece("a",300.0),Piece("c",100.0)]
  self.assertEqual([p.title for p in sort_by_price(ps)],["c","a","b"])
 def test_size_line(self):
  self.assertEqual(size_line(Piece("a",1,24,36)),"24 x 36 in"); self.assertIsNone(size_line(Piece("b",1)))
if __name__=="__main__": unittest.main()
