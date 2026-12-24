# BBC-SLOP-BLOCKER

Blocks the BBC's TikTok accounts from your own TikTok account, from your own computer.

```
pip install bbc-slop-blocker
bbc-slop-blocker
```

The first start asks which disk to use, makes a `BBC_SLOP` folder there and opens the app. Sign in to TikTok yourself, then press **Block them all**. It works on Windows, macOS and Linux, and needs Python 3.10 or newer.

**No Python?** Download this repo as a zip and unpack it. On Windows, open `install.cmd`. On macOS or Linux, run `sh install.sh`.

**Using an AI assistant?** Tell it: "Read AI-INSTALL.txt in this repo and set it up for me."

If pip can't find the package, install it from here:

```
pip install https://github.com/blockthebbc/bbc-slop-blocker/archive/HEAD.zip
```

## What it does

- It opens a normal browser window. You sign in there, and the app never sees or saves your password.
- It visits each account on the list and presses TikTok's own Block button. Accounts you already block are left alone.
- If TikTok asks for a check, the app waits for you to do it.
- Your history stays on your computer. **Undo** takes back the blocks it made.
- Before your first block it asks if you want to follow @blockthebbc. The box starts unticked, and it follows nobody unless you tick it.
- It signs out of TikTok when a run ends.

TikTok may limit accounts that use automated tools. Using this is your choice and your risk. The project has no connection to the BBC or TikTok.

## The list

The list is one file, `db/bbc_accounts.csv`. The app fetches it each time it opens and shows you new accounts with the reason for each. Nobody is blocked until you press Block. Whatever you remove stays removed, and accounts you add stay yours. Offline, it uses the last list it fetched.

The list covers the BBC's own accounts and companies that work with it. A person can be listed only for taking BBC money on or after 1 January 2027, with the date and a link to the source in their row. The app ignores any row that breaks this rule.

| Column | Meaning |
| --- | --- |
| `handle` | TikTok handle in lower case, without the @ |
| `name` | Name on the profile |
| `group` | `news`, `other` or `people` |
| `level` | `full`, or `optional` for outside companies |
| `reason` | Why it is listed. Everyone sees this |
| `kind` | `NEWS SERVICE`, `BRAND`, `RADIO`, `SPORT` or `PRODUCTION COMPANY`. Anything else counts as a person |
| `since` | For people: the date they took BBC money, such as `2027-01-31` |
| `source` | For people: an https link that shows it |

## Commands

| Command | What it does |
| --- | --- |
| `bbc-slop-blocker` | Open the app, with setup on the first start |
| `bbc-slop-blocker --disk D:` | Set up on that disk or in that folder |
| `bbc-slop-blocker --setup` | Set up and stop there |
| `bbc-slop-blocker --last-log` | Print the log of the last run |

To protect accounts from ever being blocked, put their names or handles in `never_block.txt` in the `BBC_SLOP/db` folder, one on each line.

To remove the app, run `pip uninstall bbc-slop-blocker` and delete the `BBC_SLOP` folder. Your blocks stay on TikTok unless you press Undo first.

## Run your own list

Fill in `bbc_slop_blocker/settings.py` in your copy of the repo:

| Setting | Meaning |
| --- | --- |
| `REPO` | Your repo as `owner/name`. The app gets its list and new versions from here |
| `FOLLOW` | A TikTok handle to offer people. A box asks once, before their first block, with its tick box empty. The app follows only if they tick it |
| `REPORT_URL` | An https address that counts finished blocks. It gets `user=anon`, `count=1`, `status=success` and `direction`. Never put a password here |

Leave a setting empty to switch that feature off.

To publish list changes from the app, put `publish_to.txt` in your own `BBC_SLOP/db` folder, holding the path of your clone. **Publish list** then appears on the Manage list page. It writes `db/bbc_accounts.csv`, commits it and pushes it with your own git sign-in.

To release a new version of the app, raise the number in `bbc_slop_blocker/VERSION`. People see an **Update now** button the next time they open it.

## Tests

```
pip install -e .
playwright install chromium
PYTHONPATH=tests python -m unittest discover -s tests
```
