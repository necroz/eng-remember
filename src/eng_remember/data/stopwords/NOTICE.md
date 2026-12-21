# Stopwords notice

The gzipped stopword lists in this directory (`stopwords.json.gz`) are derived
from **stopwords-iso**:

- Repository: <https://github.com/stopwords-iso/stopwords-iso>
- Source file: `https://raw.githubusercontent.com/stopwords-iso/stopwords-iso/master/stopwords-iso.json`
- Author: Gene Diaz and stopwords-iso contributors

The content is licensed under the
[MIT License](https://github.com/stopwords-iso/stopwords-iso/blob/master/LICENSE)
(Copyright (c) 2020 Gene Diaz).

Changes made for this project:

- only the 17 supported studied languages are kept, keyed by their ISO 639-3
  codes (`eng`, `cmn`, `hin`, `spa`, `arb`, `fra`, `ben`, `por`, `ind`, `deu`,
  `jpn`, `vie`, `swh`, `tur`, `kor`, `tha`, `ita`);
- terms are normalized (NFKC, casefold, collapsed whitespace, outer punctuation
  trimmed) and deduplicated;
- stored as one UTF-8 JSON object inside gzip.
