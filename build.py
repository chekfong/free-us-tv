"""Build a combined English-only US playlist (Pluto TV, Samsung TV Plus, Plex, Roku)
and one merged TV guide that covers every channel in it.

Runs every 2 hours on GitHub Actions.
Reads:   favorites.txt         (channel names to pin in a Favorites group at the top)
Writes:  playlist.m3u, epg.xml.gz
Updates: channel_numbers.json  (remembers every channel's number so it never changes)
"""
import collections
import concurrent.futures
import datetime as dt
import gzip
import io
import json
import os
import re
import urllib.request
import xml.etree.ElementTree as ET

M3U = "https://raw.githubusercontent.com/BuddyChewChew/app-m3u-generator/main/playlists/{}.m3u"
EPG = "https://github.com/matthuisman/i.mjh.nz/raw/master/{}.xml.gz"

# Earlier sources win when the same channel appears twice.
SOURCES = [  # (name, playlist file, guide file)
    ("pluto", "plutotv_us", "PlutoTV/us"),
    ("plex", "plex_us", "Plex/all"),  # "all" has guides for more Plex channels
    ("roku", "roku_all", "Roku/all"),
]

# The guide link written into the playlist. On GitHub this points at this repo's own epg.xml.gz.
repo = os.environ.get("GITHUB_REPOSITORY", "YOUR-NAME/free-us-tv")
EPG_URL = f"https://raw.githubusercontent.com/{repo}/main/epg.xml.gz"

FAVORITES_FILE = "favorites.txt"
NUMBERS_FILE = "channel_numbers.json"
FAVORITES_GROUP = "★ Favorites"
BLOCK = 400        # each group gets its own range of 400 numbers (e.g. 100-499)
FIRST_BLOCK = 100  # 1-99 are kept for Favorites

SPANISH_GROUPS = {"En Español", "Latino"}
SPANISH = re.compile(
    r"\b(en español|español|espanol|latino|latinus|noticias|novela|novelas|películas|peliculas|"
    r"cine|univision|telemundo|azteca|vix|estrella|canal|deportes|clásico|acción|n\+|gratis|"
    r"delito|caso cerrado|autopista|buen viaje|freetv|telediario|amor|cuando|vas o no vas|"
    r"venevisi\w*|caracol|sangre|ciencia|explora|familia|comercio|en alerta|estelar|concursos|"
    r"salvaje|naturaleza|novelisima|pelimex|pitufo|tarima|teleonce|misterios|asesinatos|"
    r"fiebre|ideas en|latina|latinx|wapa|brazuca|éxitos|exitos|del|de los|sin resolver)\b",
    re.I)
SPANISH_LETTERS = re.compile(r"[ñáíóú¿¡ç]", re.I)  # é is left out on purpose (Pokémon, Café)

# Rename other services' groups to Pluto's names so each category appears once
GROUP_MAP = {
    # Samsung
    "Sports & Outdoors": "Sports", "Motor Sports": "Sports", "Action & Drama": "Drama",
    "Home & Food": "Home + Food", "Reality TV": "Reality", "Crime": "True Crime",
    "News & Opinion": "News + Opinion", "Nature, History & Science": "History + Science",
    "Sci-Fi & Horror": "Sci-Fi", "Reality Competition": "Competition Reality",
    "Western & Classic TV": "Classic TV", "Anime & Gaming": "Anime",
    "Game Shows": "Daytime + Game Shows", "Music": "Music Videos",
    "Lifestyle & Pop Culture": "Entertainment",
    # Roku
    "TV & Entertainment": "Entertainment", "News": "News + Opinion", "Crime Drama": "True Crime",
    "Animated": "Kids", "Children-Music": "Kids", "Documentary": "History + Science",
    "Educational": "History + Science", "Environment": "Animals + Nature",
    "Animals": "Animals + Nature", "Cooking": "Home + Food", "Home Improvement": "Home + Food",
    "Auto & Motorsports": "Sports", "Pro Wrestling": "Sports", "Bowling": "Sports",
    "Card Games": "Sports", "Game Show": "Daytime + Game Shows", "Romance": "Drama",
    "Weather": "News + Opinion", "Paranormal": "Sci-Fi", "Gaming & Tech": "Anime",
    "Faith & Family": "Entertainment", "Health": "Entertainment", "Auction": "Reality",
    "Shopping": "Entertainment", "Other": "Entertainment",
}

# Plex puts every channel in one "United States" group, so guess a group from the name.
# First match wins; anything left over goes to Entertainment.
GUESS = [
    ("Season's Greetings", r"christmas|holiday|xmas"),
    ("Local News", r"local now|very carolina|wsoc|wxii|wyff"),
    ("News + Opinion", r"news|euronews|france 24|cheddar|weather|accuweather|bloomberg|politic|cnn|"
                       r"60 minutes|48 hours|today all day|usa today|reuters|yahoo finance|grio|"
                       r"prof g|vice\b|tmz"),
    ("Kids", r"kids|cartoon|beyblade|moonbug|toon|junior|baby|garfield|nick|pbs kids|"
             r"my little pony|power rangers|sonic|strawberry|teletubbies|wiggles|transformers|"
             r"yu-gi-oh|hasbro|ryan|pocket\.watch|preston|unspeakable|mrbeast|animation|"
             r"dungeons|pink panther|brat\b|skwad|dove\b"),
    ("Anime", r"anime"),
    ("Sports", r"sport|cornhole|bassmaster|fishing|f1\b|fight|cricket|bowling|racing|racer|wrestl|"
               r"aew|wwe|golf|pga|poker|boxing|kickbox|glory|mma|ufc|one championship|dazn|fifa|"
               r"motogp|nhra|speed|pickle|fuel tv|stadium|swac|pac-12|team usa|nesn|man city|"
               r"inter 24|strongman|hard knocks|jim rome|overtime|wired2fish|fish|waypoint|slopes|"
               r"outside\b|unbeaten|dp world|tennis|billiard|top gear|fifth gear|powernation|"
               r"outdoor|hunt|surf|ski\b|nfl|nba|mlb|nhl|soccer|football"),
    ("True Crime", r"crime|detective|court|dateline|forensic|justice|cops|murder|trials|"
                   r"investigat|mysteri|frost|nancy grace|live pd|on patrol|jail|trooper|sheriff|"
                   r"cold case|first 48|fbi|evil|behind bars|lockup|killer|medical examiner"),
    ("Travel", r"travel|nomad|journy|escapes"),
    ("Home + Food", r"food|cook|kitchen|chef|dine|home|craft|garden|renovat|diy|bride|bed\b|"
                    r"tastemade|gusto|yummy|emeril|jamie oliver|martha stewart|baking|menu|"
                    r"no reservations|this old house|design|property|tiny house|repair shop|"
                    r"antique|kfood|magnolia|how to|bob ross|spa\b"),
    ("Sci-Fi", r"sci-?fi|horror|paranormal|doctor who|farscape|dread|spoopy|beyond|dark matter|"
               r"cosmic|continuum|alien|monster|terror|scream|fear|andromeda|stargate|outer limits|"
               r"walking dead|z nation|ghost|unxplained|unidentified|shudder|asylum|fright|"
               r"midnight pulp|outpost|librarians|outersphere"),
    ("Westerns", r"western|bonanza|cowboy|gunsmoke|rifleman|wanted: dead|death valley"),
    ("Music Videos", r"music|rock|hits|country|listening|jazz|vevo|stingray|radio|xite|k-pop|"
                     r"hip-hop|r&b|trace|qello|veeps|concert|alternative|wu tang|"
                     r"\b80s\b|90s|'90s|y2k"),
    ("Animals + Nature", r"nature|animal|pet\b|pets|dog|cesar|wild|earth|paws"),
    ("History + Science", r"history|science|curiosity|space|planet|war\b|combat|documentar|"
                          r"discover|engineer|jobs|mythbusters|startalk|genealogy|mayday|"
                          r"get\.factual|medical"),
    ("Daytime + Game Shows", r"game show|feud|gladiator|dr\. phil|judge|price is|buzzr|"
                             r"deal or no deal|supermarket sweep|name game|quiz|wipeout|"
                             r"hot bench|doctors|wendy|gametv"),
    ("Comedy", r"comedy|sitcom|laugh|laff|lol!|funny|alf\b|corner gas|dick van dyke|lucy|"
               r"mr\. bean|carol burnett|johnny carson|graham norton|snl|ifc|portlandia|"
               r"kim's convenience|conners|anger management|lampoon|failarmy|"
               r"people are awesome|penn & teller|mst3k|are we there yet|hot ones"),
    ("Classic TV", r"classic|retro|flashback|vintage|nostalgi|\b(50|60|70)s\b|green acres|"
                   r"highway to heaven|addams|that girl|ed sullivan|shout!"),
    ("Reality", r"reality|bachelor|unscripted|real\b|housewi|extreme|auction|caught|dance moms|"
                r"duck dynasty|keeping up|say yes|love island|love &|married|biggest loser|"
                r"osbournes|wicked tuna|ice road|highway thru|ice pilots|jade|repo\b|"
                r"million dollar|bravo|wedding|nosey|confess|bondi|shouldn't be alive|survive|"
                r"cheaters|growing up|love after"),
    ("Drama", r"drama|soap|eastenders|series|baywatch|nash bridges|nashville|heartland|nikita|"
              r"nip/tuck|scandal|rookie blue|designated survivor|lone star|mi-5|silent witness|"
              r"mcleods|vikings|bold and the beautiful|21 jump|degrassi|heat of the night|"
              r"teen wolf|sherlock|weeds|prime suspect|cw forever|cw gold|ion mystery"),
    ("Movies", r"movie|cinema|film|flix|\w*pix|theater|theatre|thrillers|hi-yah|el rey|tribeca|"
               r"trailers|lionsgate|50 cent|mgm presents|made in hollywood|asiancrush|bollywood|"
               r"nolly|cindie"),
]


def fetch(url):
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
    with urllib.request.urlopen(req, timeout=120) as r:
        return r.read()


def parse_m3u(text):
    lines = text.splitlines()
    out = []
    for i, line in enumerate(lines):
        if line.startswith("#EXTINF"):
            j = i + 1
            while j < len(lines) and lines[j].startswith("#"):
                j += 1
            out.append([line, lines[i + 1:j + 1]])
    return out


def name(line):
    return line.rsplit(",", 1)[-1].strip()


def attr(line, key):
    m = re.search(key + r'="([^"]*)"', line)
    return m.group(1) if m else ""


def set_attr(line, key, value):
    if f'{key}="' in line:
        return re.sub(key + r'="[^"]*"', f'{key}="{value}"', line, count=1)
    return line.replace("#EXTINF:-1", f'#EXTINF:-1 {key}="{value}"', 1)


def norm(n):
    n = n.lower()
    n = re.sub(r"\b(by|from|presented by|hosted by)\b.*", "", n)
    n = re.sub(r"\(.*?\)|\[.*?\]", "", n)
    n = re.sub(r"\b(hd|tv|channel|the|network|east|west|us|usa)\b", "", n)
    return re.sub(r"[^a-z0-9]", "", n)


def when(s):
    """Turn a guide time like '20261130234509 +0000' into a date and time."""
    s = s.strip()
    if " " not in s:
        s += " +0000"
    return dt.datetime.strptime(s, "%Y%m%d%H%M%S %z")


def is_spanish(n, group):
    return group in SPANISH_GROUPS or bool(SPANISH.search(n) or SPANISH_LETTERS.search(n))


def guess_group(n):
    for group, pattern in GUESS:
        if re.search(r"\b(?:" + pattern + ")", n, re.I):  # match at the start of a word
            return group
    return "Entertainment"


PLEX_GRID = "https://epg.provider.plex.tv/grid?channelGridKey={}&date={}"


def plex_listings(cid, token, days):
    """Ask Plex's own guide for a channel's shows on the given days. Returns <programme> entries."""
    m = re.fullmatch(r"[0-9a-f]{24}-([0-9a-f]{24})", cid)
    if not m or not token:
        return []
    out = []
    for day in days:
        req = urllib.request.Request(PLEX_GRID.format(m.group(1), day), headers={
            "Accept": "application/json", "X-Plex-Token": token, "User-Agent": "Mozilla/5.0"})
        try:
            with urllib.request.urlopen(req, timeout=20) as r:
                items = json.load(r).get("MediaContainer", {}).get("Metadata", [])
        except (OSError, ValueError):
            continue
        for item in items:
            for media in item.get("Media", []):
                if not media.get("beginsAt") or not media.get("endsAt"):
                    continue
                fmt = lambda t: dt.datetime.fromtimestamp(t, dt.timezone.utc).strftime("%Y%m%d%H%M%S +0000")
                p = ET.Element("programme", {"channel": cid, "start": fmt(media["beginsAt"]),
                                             "stop": fmt(media["endsAt"])})
                show = item.get("grandparentTitle")
                ET.SubElement(p, "title").text = show or item.get("title", "")
                if show and item.get("title"):
                    ET.SubElement(p, "sub-title").text = item["title"]
                if item.get("summary"):
                    ET.SubElement(p, "desc").text = item["summary"]
                for genre in item.get("Genre", []):
                    ET.SubElement(p, "category").text = genre.get("tag", "")
                if item.get("thumb"):
                    ET.SubElement(p, "icon", {"src": item["thumb"]})
                out.append(p)
    return out


def load_numbers():
    if os.path.exists(NUMBERS_FILE):
        with open(NUMBERS_FILE, encoding="utf-8") as f:
            return json.load(f)
    return {"groups": {}, "channels": {}}


def assign_numbers(keep, numbers):
    """Give each channel a number that stays the same every day.

    Each group owns a range of BLOCK numbers. New channels get the next free number in
    their group's range. Channels that disappear keep their number in case they come back.
    """
    groups, chans = numbers["groups"], numbers["channels"]
    used = set(chans.values())
    for line, _ in keep:
        key, g = norm(name(line)), attr(line, "group-title")
        if key in chans:
            continue
        if g not in groups:
            groups[g] = max(groups.values(), default=FIRST_BLOCK - BLOCK) + BLOCK
        start = groups[g]
        n = next((i for i in range(start, start + BLOCK) if i not in used), None)
        if n is None:  # the group's range is full: use the overflow area at the very end
            n = max(max(used, default=0) + 1, 20000)
        chans[key] = n
        used.add(n)
    return [(set_attr(line, "tvg-chno", chans[norm(name(line))]), rest) for line, rest in keep]


def load_favorites():
    """Read favorites.txt. Returns [(channel number, channel name), ...].

    A section line like "[20] Drama" makes the channels below it start at number 20.
    """
    if not os.path.exists(FAVORITES_FILE):
        return []
    out, number = [], 1
    with open(FAVORITES_FILE, encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line or line.startswith("#"):
                continue
            section = re.match(r"\[(\d+)\]", line)
            if section:
                # never go backwards, so two channels can't end up with the same number
                number = max(number, int(section.group(1)))
                continue
            out.append((number, line))
            number += 1
    return out

def main():
    seen, keep, stats = set(), [], collections.Counter()
    for source, playlist, _ in SOURCES:
        items = parse_m3u(fetch(M3U.format(playlist)).decode("utf-8", "ignore"))
        for line, rest in items:
            n, g = name(line), attr(line, "group-title")
            if is_spanish(n, g):
                stats[f"{source} spanish removed"] += 1
                continue
            if norm(n) in seen:
                stats[f"{source} duplicates removed"] += 1
                continue
            seen.add(norm(n))
            if source == "plex":
                g2 = guess_group(n)
            else:
                g2 = GROUP_MAP.get(g, g) if source != "pluto" else g
            if g2 != g:
                line = set_attr(line, "group-title", g2)
            keep.append((line, rest))
            stats[f"{source} kept"] += 1

    keep.sort(key=lambda x: (attr(x[0], "group-title").lower(), name(x[0]).lower()))
    for line, rest in parse_m3u(open("asia.m3u", encoding="utf-8").read()):
        keep.append((line, rest))
    have = {norm(name(k[0])) for k in keep}
    for source, playlist, prefix in (("pluto", "plutotv_gb", "UK "), ("plex", "plex_gb", "UK "), ("pluto", "plutotv_ca", "Canada "), ("plex", "plex_ca", "Canada ")):
        for line, rest in parse_m3u(fetch(M3U.format(playlist)).decode("utf-8", "ignore")):
            n = name(line)
            if norm(n) not in have and not is_spanish(n, attr(line, "group-title")):
                have.add(norm(n))
                g = guess_group(n) if source == "plex" else attr(line, "group-title")
                keep.append((set_attr(line, "group-title", prefix + g), rest))
    keep = [k for k in keep if name(k[0]) not in open("dead.txt", encoding="utf-8").read().splitlines()]

    # Load every guide
    progs = collections.defaultdict(list)  # channel id -> its listings
    chan_el = {}                           # channel id -> its <channel> entry
    by_name = {}                           # channel name -> an id that has listings
    for _, _, guide in SOURCES + [("", "", "PlutoTV/gb"), ("", "", "PlutoTV/ca")]:
        root = ET.parse(io.BytesIO(gzip.decompress(fetch(EPG.format(guide))))).getroot()
        for p in root.iter("programme"):
            progs[p.get("channel")].append(p)
        for ch in root.iter("channel"):
            cid = ch.get("id")
            chan_el.setdefault(cid, ch)
            if progs.get(cid):
                by_name.setdefault(norm(ch.findtext("display-name") or ""), cid)

    # Some channels use a different id in the playlist than in the guide.
    # If a channel has no listings under its own id, look it up by name instead.
    for i, (line, rest) in enumerate(keep):
        cid = attr(line, "tvg-id")
        alt = by_name.get(norm(name(line)))
        if not progs.get(cid) and alt and alt != cid:
            line = set_attr(line, "tvg-id", alt)
            if 'channel-id="' in line:
                line = set_attr(line, "channel-id", alt)
            keep[i] = (line, rest)
            stats["relinked to guide by name"] += 1

    numbers = load_numbers()
    keep = assign_numbers(keep, numbers)
    with open(NUMBERS_FILE, "w", encoding="utf-8") as f:
        json.dump(numbers, f, indent=1, sort_keys=True)
        f.write("\n")

    # Favorites: copies of chosen channels in their own group at the top, numbered 1, 2, 3...
    by_key = {norm(name(line)): (line, rest) for line, rest in keep}
    favorites, missing = [], []
    for number, fav in load_favorites():
        hit = by_key.get(norm(fav))
        if hit is None:
            missing.append(fav)
            continue
        line, rest = hit
        line = set_attr(line, "group-title", FAVORITES_GROUP)
        line = set_attr(line, "tvg-chno", number)
        favorites.append((line, rest))

    with open("playlist.m3u", "w", encoding="utf-8") as f:
        f.write(f'#EXTM3U url-tvg="{EPG_URL}"\n')
        for line, rest in favorites + keep:
            f.write(line + "\n" + "\n".join(rest) + "\n")

    # Yesterday's guide (from the last run). Some channels' new listings only start later
    # today, so earlier hours are filled in from yesterday's copy.
    old = collections.defaultdict(list)
    if os.path.exists("epg.xml.gz"):
        try:
            for p in ET.parse(gzip.open("epg.xml.gz")).getroot().iter("programme"):
                old[p.get("channel")].append(p)
        except (OSError, ET.ParseError):
            pass

    now = dt.datetime.now(dt.timezone.utc)
    cutoff = now - dt.timedelta(hours=6)  # drop shows that ended more than 6 hours ago
    lists, firsts, channels = {}, {}, []
    for line, _ in keep:
        cid = attr(line, "tvg-id")
        if cid in lists:
            continue
        ch = chan_el.get(cid)
        if ch is None:  # no guide entry at all: add the name and logo so it still looks right
            ch = ET.Element("channel", {"id": cid})
            ET.SubElement(ch, "display-name").text = name(line)
            if attr(line, "tvg-logo"):
                ET.SubElement(ch, "icon", {"src": attr(line, "tvg-logo")})
        channels.append(ch)
        new = [p for p in progs.get(cid, []) if when(p.get("stop")) > cutoff]
        first = min((when(p.get("start")) for p in new), default=None)
        carried = [p for p in old.get(cid, []) if when(p.get("stop")) > cutoff
                   and (first is None or when(p.get("stop")) <= first)]
        if carried:
            stats["channels filled from yesterday"] += 1
        lists[cid], firsts[cid] = carried + new, first

    # Plex channels that still have nothing on right now: ask Plex's own guide
    def on_now(ps):
        return any(when(p.get("start")) <= now < when(p.get("stop")) for p in ps)

    token = next((m.group(1) for line, rest in keep for u in rest
                  for m in [re.search(r"X-Plex-Token=([^&\s]+)", u)] if m), None)
    days = [(now + dt.timedelta(days=d)).strftime("%Y-%m-%d") for d in (0, 1)]
    gaps = [cid for cid, ps in lists.items() if re.fullmatch(r"[0-9a-f]{24}-[0-9a-f]{24}", cid)
            and not on_now(ps)]
    with concurrent.futures.ThreadPoolExecutor(8) as pool:
        for cid, extra in zip(gaps, pool.map(lambda c: plex_listings(c, token, days), gaps)):
            have = {p.get("start") for p in lists[cid]}
            first = firsts[cid]
            extra = [p for p in extra if when(p.get("stop")) > cutoff and p.get("start") not in have
                     and (first is None or when(p.get("stop")) <= first)]
            if extra:
                stats["plex channels filled from Plex directly"] += 1
                lists[cid] += extra

    # Clean up: put each channel's shows in time order and drop any that overlap the one before
    for cid, ps in lists.items():
        clean, end = [], None
        for p in sorted(ps, key=lambda p: when(p.get("start"))):
            if end is None or when(p.get("start")) >= end:
                clean.append(p)
                end = when(p.get("stop"))
        lists[cid] = clean

    programmes = [p for ps in lists.values() for p in ps]
    showing = sum(1 for ps in lists.values() if on_now(ps))
    root = ET.Element("tv", {"generator-info-name": "free-us-tv"})
    root.extend(channels)
    root.extend(programmes)
    data = ET.tostring(root, encoding="utf-8", xml_declaration=True)
    with gzip.open("epg.xml.gz", "wb") as f:
        f.write(data)

    print(f"{len(keep)} channels, {showing} showing what's on right now, "
          f"{len(programmes)} listings, {len(favorites)} favorites")
    print(dict(stats))
    if missing:
        print("Favorites not found (check the spelling in favorites.txt):", missing)
    if favorites and int(attr(favorites[-1][0], "tvg-chno")) >= FIRST_BLOCK:
        print(f"Warning: favorites go past {FIRST_BLOCK - 1} and will share numbers with other channels")

if __name__ == "__main__":
    main()
