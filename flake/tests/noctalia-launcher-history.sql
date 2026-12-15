-- Fixture History: an exact title match with one visit, a frequent partial
-- match, a row that matches only if `%` were a wildcard, and an unrelated row.
CREATE TABLE urls (url TEXT, title TEXT, visit_count INTEGER, last_visit_time INTEGER);
INSERT INTO urls VALUES
  ('https://frequent.test/rust-50%-o''brien', 'often', 90, 2),
  ('https://exact.test/', 'rust 50% o''brien', 1, 1),
  ('https://wild.test/rust-50x-o''brien', 'wildcard is literal', 99, 3),
  ('https://unrelated.test/', 'unrelated', 500, 4);
