# Third-party provenance

`aBogus.py`, `sm3.py`, `websign.py`, `params.py`, `douyin_params.py` and
`signing.py` implement Douyin web request signing and are adapted from:

- `Evil0ctal/Douyin_TikTok_Download_API` (Apache-2.0)
  https://github.com/Evil0ctal/Douyin_TikTok_Download_API
- `SeaWork-Labs/douyin-downloader` (packaging/adaptation of the signing layer)
  https://github.com/SeaWork-Labs/douyin-downloader

The original copyright notices and license references are kept in the file
headers. `dsh_douyin.py` is this project's own minimal profile client and
formatter built on top of that signing layer.