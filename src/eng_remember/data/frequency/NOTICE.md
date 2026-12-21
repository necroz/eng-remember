# Frequency lists notice

The gzipped word lists in this directory (`*.txt.gz`) are derived from
**FrequencyWords** 2018 (word frequencies from OpenSubtitles subtitles):

- Repository: <https://github.com/hermitdave/FrequencyWords>
- Source files:
  `https://raw.githubusercontent.com/hermitdave/FrequencyWords/master/content/2018/{dir}/{dir}_50k.txt`
  (for `hi` and `ja`, whose 2018 dataset ships only frequency-ordered
  `hi_full.txt` / `ja_full.txt`, the top 20,000 entries of those files are
  used)
- Author: Hermit Dave and FrequencyWords contributors

The content is licensed under the
[Creative Commons Attribution-ShareAlike 4.0 International License](https://creativecommons.org/licenses/by-sa/4.0/)
(CC-BY-SA 4.0).

Changes made for this project:

- reduced each language to its top 20,000 entries;
- `cmn` merges `zh_cn` and `zh_tw`, and `por` merges `pt` and `pt_br`, summing
  counts of the same word before taking the top 20,000;
- terms are normalized (NFKC, casefold, collapsed whitespace, outer punctuation
  trimmed), deduplicated, and stored one per line as UTF-8 text inside gzip
  files.
