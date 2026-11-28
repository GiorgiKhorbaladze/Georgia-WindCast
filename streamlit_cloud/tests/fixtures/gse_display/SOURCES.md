# GSE website display fixtures (Issue #74)

Authentic GSE 3-minute export files and the GSE website JavaScript, retrieved on 28.11.2026
(Tbilisi evening) during the owner-directed audit. Files are stored byte-for-byte; times in the
file names are Tbilisi local time (UTC+4).

## XML files

Base URL: `https://admin.gse.com.ge/storage/uploads/fact/`

| File | SHA256 |
|---|---|
| `GSE_EXPORT_NEW_PERIOD_03M_28112026_1930.XML` | `d3c693ac9497ebefd62da5b2e7195afab2c66235d9e6fe646e40de29db25e798` |
| `GSE_EXPORT_NEW_PERIOD_03M_28112026_1945.XML` | `d206b8690c3c52f5d3e679501f051d489360a6c4ddd789579321100df8b0d49e` |
| `GSE_EXPORT_NEW_PERIOD_03M_28112026_1954.XML` | `575ba7c19858f37bb2fa02e8ee4a90674f33deb70e3e6e0ceea105ae3cf44912` |
| `GSE_EXPORT_NEW_PERIOD_03M_28112026_1957.XML` | `3203a7f9456c7e016f715e772c64d3d6c233a90869268ea753306c9a8f3df029` |
| `GSE_EXPORT_NEW_PERIOD_03M_28112026_2000.XML` | `734541f7053e40059e10ea503c42eea35742bff656d5107eaf3ccc74060a3f3a` |
| `GSE_EXPORT_NEW_PERIOD_03M_28112026_2003.XML` | `1f5b8a7dd01b9c1938fd11ba99d612ef3a962ba035bdfe044d13241e64e4ea63` |
| `GSE_EXPORT_NEW_PERIOD_03M_28112026_2006.XML` | `231ba064575d5a78043523525424452d0c18ed7c4ebfbedda96832ff41353d95` |
| `GSE_EXPORT_NEW_PERIOD_03M_28112026_2009.XML` | `d93e4089e18b3d919fe7d6954d0ad57d6e8b20fe6ddcab3d60832bb5399289ac` |
| `GSE_EXPORT_NEW_PERIOD_03M_28112026_2012.XML` | `2d022bb94bc77a513b1639adc9138c5f7f414a52eed6c29ca7d507ecac8b1cec` |
| `GSE_EXPORT_NEW_PERIOD_03M_28112026_2015.XML` | `af67cefc4967f979def76d2a46ba4a14c1b5a64f51bca598e6f9d718bac5638a` |
| `GSE_EXPORT_NEW_PERIOD_03M_28112026_2018.XML` | `b9e7597670945ceac257cb5b21b1978c2df74baa381aa6954476f2bb26393656` |

## Website code

| URL | SHA256 | Use |
|---|---|---|
| `https://gse.com.ge/assets/PowerGrid-DM9clxfu.js` | `3dab247c66d1cdb8de550af326119ec48dc67a50b1b8042aa64e21b23ef644be` | mapper function `l`, excerpt in `mapper_excerpt.js` |
| `https://gse.com.ge/assets/useGseData-EDXHyi4_.js` | `16026bbd196b6740b2ab6bec5e0477a5f9eb1a87dac78cfb680b36dd7c6bde7d` | data hook: block key = trimmed `Name`; `value` = sum of all `EL=P`, `IN=MvAvr03m` rows |

Asset file names are content-hashed and change with site releases. Re-read them from
`https://gse.com.ge/ka` (the HTML's script references) instead of assuming these names.

## Reproduce

```
cd streamlit_cloud
python tests/fixtures/gse_display/compare.py          # all fixtures, needs Node
python tests/fixtures/gse_display/compare.py NEW.XML  # any other authentic file
```

The harness builds the blocks as the site's data hook does, runs the exact mapper excerpt in Node
and compares hydro, thermal, wind, solar, generation, import, export and displayed consumption with
`balance.parse_balance`. Tolerance: 0.01 MW. Result on 28.11.2026: difference 0 for all 11 files.

## Limits

- This is the **observed presentation algorithm** of GSE's public website on 28.11.2026. It is
  not evidence of a settlement or accounting rule, nor of physical national coverage.
- The site treats missing blocks as 0, takes the first matching row, and uses browser-local time.
  `balance.py` does not copy these weaknesses: missing or duplicate blocks or lines fail
  explicitly, and time comes from the file's `Export Time` (UTC+4).
- All 11 samples have headline import 0. The other directions are pinned by test-only synthetic
  variants in `tests/test_gse_display.py`.
