# Check-in

Each person gets a personal link. Opening it checks them in once, and that's it.
Check-ins are recorded by a [Cloudflare Worker](https://developers.cloudflare.com/workers/)
backed by a [D1](https://developers.cloudflare.com/d1/) database; a small Python CLI
(`checkin.py`) sets everything up and manages people and links from your machine.

You can run as many separate lists ("sites") as you like. A site's name is
used for everything:

    site "hello"  →  URL       https://hello.<your-subdomain>.workers.dev
                  →  database  hello
                  →  folder    sites/hello/   (people, links, page text, keys)

## Requirements

- A free [Cloudflare account](https://dash.cloudflare.com/sign-up) (Workers + D1)
- Node.js 22+ (Wrangler is installed locally via npm on first run)
- Python 3 (standard library only — nothing to `pip install`)

## Install

    git clone https://github.com/itsdeveloperkev/phishtest.git
    cd phishtest

## Make a site

    ./checkin.py new hello

`new` does everything:
1. installs wrangler and opens the Cloudflare login if needed
2. creates the database `hello`. If one with that name already exists, it asks first.
3. generates the keys on this machine (stored in `sites/hello/config.json`, chmod 600)
4. deploys the Worker `hello` and uploads the keys in the same step
5. uploads the page text and tests that everything works

Make another site for another list any time: `./checkin.py new 5am`.

## Add people

**From a spreadsheet** (.xlsx, .ods from LibreOffice, .csv, or .txt with one name per line):

    ./checkin.py import ~/Downloads/staff.xlsx

It reads the first sheet. It uses a `Name` column if there is one, or joins
`First Name` and `Last Name`. If there's neither, it uses the first column.
It shows you what it found before making anything.

**By typing:**

    ./checkin.py add                        # type names, Enter on a blank line to finish
    ./checkin.py add "Jane Doe" "Bob Smith"

Names must be unique within a site. If a name is already taken, it asks for a
different one (e.g. with their last name), or you can press Enter to skip.

## Where the links are

| File | What |
|---|---|
| `sites/<site>/links.txt` | Each name with their link under it, ready to copy and paste |
| `sites/<site>/roster.csv` | name, link, checked_in, checkin_time (open in LibreOffice/Excel) |

## See who checked in

    ./checkin.py pull

This fills `checked_in` (Yes/No) and `checkin_time` in roster.csv and lists
who hasn't checked in yet.

## Check-in page text

Edit `sites/<site>/page.txt`, then run `./checkin.py page`. It goes live straight
away, with no redeploy.

    HEADING = Hi {name}
    MESSAGE = Good job for checking in today, thank you! Please come to my office to grab a sweet treat.

`{name}`, `{time}` and `{date}` get filled in. Add more `MESSAGE =` lines for more
lines of text. Everyone sees this same page on their first click and on any
click after it.

## Timezone

Check-in timestamps use the timezone set by `TZ_NAME` near the top of `checkin.py`
(default `UTC`). Set it to any IANA timezone, e.g. `America/New_York` or
`Europe/London`, then redeploy with `./checkin.py deploy`.

## Choosing the site

With one site, every command uses it. With several, commands show a menu
(Enter picks the last one you used), or you can name the site: `-s hello`.

    ./checkin.py sites          # list sites, people, check-ins, URLs

## Other commands

    ./checkin.py revoke "Jane Doe"   # kill her link; ./checkin.py links gives her a new one
    ./checkin.py remove hello        # delete the Worker + database (asks you to type the name);
                                     # the folder is moved to deleted-sites/
    ./checkin.py setup -s hello      # redeploy and re-upload keys if something's off
    ./checkin.py check -s hello      # test: reachable / admin key / links verify
    ./checkin.py deploy -s hello     # after editing src/worker.js

## How check-in works

- It's a one-time check-in. The first time someone opens their link, it records
  them. Later clicks show the same page and record nothing.
- The page's JavaScript does the check-in, so email security scanners that
  preview links don't create fake check-ins.
- Links are made and signed on this machine. Cloudflare only stores the keys,
  plus name, time, IP and browser for each check-in. Whoever has a link can
  check that person in.

## A note on use

This tool records who opens a personalised link, including their IP address and
browser. Only use it with people who know and agree to be checked in this way
(an event, a class, a team, a security-awareness exercise you're authorised to
run). You are responsible for using it lawfully and for handling the data it
collects (names, links, IPs) responsibly.

## License

[MIT](LICENSE) — free to use, modify and distribute, provided **as is** and
without warranty of any kind. Use at your own risk.
