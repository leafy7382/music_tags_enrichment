#!/usr/bin/env python3
"""Multi-source music catalog reconciler for music_catalog.db.

Strictly read-only with respect to $HOME/Music (this script never opens or
touches any audio files — it only reads from and writes reconciliation tables
into music_catalog.db, plus an HTTP cache in reconcile_cache.db).

Supported live public APIs (no paid keys required):
  - Deezer Public API (ISRC lookup -> album + UPC/barcode + tracklist; album search)
  - MusicBrainz API v2 (existing MBID, DiscID, Barcode/UPC, ISRC, Catalog Number,
    Album+Artist search -> full release metadata, recordings, and cross-site url-rels
    linking Discogs, AllMusic, Spotify, Apple Music, Qobuz, Wikidata, Amazon ASIN, etc.)
  - Apple iTunes Search & Lookup API (batch ID lookup, UPC lookup, regional US/TW/JP search)
  - Optional Discogs API (automatically enabled if DISCOGS_TOKEN env var or --discogs-token is set)
"""

from __future__ import annotations

import argparse
import concurrent.futures
import datetime as dt
import difflib
import json
import os
import re
import sqlite3
import sys
import threading
import time
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
from collections import defaultdict
from pathlib import Path
from typing import Any

USER_AGENT = "MusicTagsCatalogReconciler/1.0 ( https://github.com/local/music-tags-enrichment )"

# Comprehensive directory of major music catalog / metadata / discography sites
CATALOG_SITES: list[dict[str, Any]] = [
    {
        "slug": "musicbrainz",
        "name": "MusicBrainz",
        "category": "Open Community Discography",
        "url": "https://musicbrainz.org",
        "api_type": "REST API v2 (JSON/XML) + Live Data Dumps",
        "auth_required": 0,
        "free_tier": "Free & Open (CC0 core data; 1 req/sec rate limit)",
        "lookup_keys": "MBID, ISRC, Barcode/UPC/EAN, Catalog Number, CD DiscID/TOC, AcoustID, Artist/Album/Work",
        "strengths": "Best open canonical model for Works, Movements, Recordings, Releases, Classical Credits, and cross-site URL relationships (Discogs, AllMusic, Wikidata, Spotify, Apple, Qobuz).",
        "reconciled_live": 1,
        "notes": "Primary reconciliation backbone; also harvests verified cross-site links via url-rels.",
    },
    {
        "slug": "discogs",
        "name": "Discogs",
        "category": "Physical Release & Pressing Database",
        "url": "https://www.discogs.com",
        "api_type": "REST API v2 + Monthly XML Data Dumps",
        "auth_required": 1,
        "free_tier": "Free with personal access token (60 req/min); public XML dumps CC0",
        "lookup_keys": "Release ID, Master ID, Barcode, Catalog Number, Matrix/Runout, Label, Artist/Album",
        "strengths": "Unmatched physical release coverage (exact LP/CD/SACD pressings, box sets, Japanese/Taiwanese editions, vinyl track positions like A1/B4, catalog numbers, liner notes).",
        "reconciled_live": 0,
        "notes": "API returned HTTP 401 without DISCOGS_TOKEN; embedded local Discogs IDs/URLs AND MusicBrainz->Discogs url-rels are cataloged; set DISCOGS_TOKEN to enable live API calls.",
    },
    {
        "slug": "gracenote",
        "name": "Gracenote (formerly CDDB)",
        "category": "Commercial CD/Audio Metadata",
        "url": "https://www.gracenote.com",
        "api_type": "Proprietary Commercial SDK / Web API",
        "auth_required": 1,
        "free_tier": "Commercial license only (no free public API)",
        "lookup_keys": "CD TOC / CDDB DiscID, Audio Fingerprint, Artist/Album/Track",
        "strengths": "Industry-standard commercial CD TOC identification (used historically by iTunes/Apple, car head units), mood/era/tempo SonicStyle descriptors.",
        "reconciled_live": 0,
        "notes": "Commercial/closed; local iTunes_CDDB_1 / CDDB IDs preserved in catalog. Open CDDB/TOC alternatives: MusicBrainz DiscID and GNUDB.",
    },
    {
        "slug": "gnudb",
        "name": "GNUDB (freedb successor)",
        "category": "Open CDDB / CD TOC Database",
        "url": "https://gnudb.org",
        "api_type": "CDDBP / HTTP CDDB Protocol",
        "auth_required": 1,
        "free_tier": "Free for registered client apps/emails",
        "lookup_keys": "CDDB DiscID + CD TOC frame offsets",
        "strengths": "Open community successor to freedb for CD ripper TOC lookups.",
        "reconciled_live": 0,
        "notes": "Requires registered application/developer email on hello string; MusicBrainz DiscID/TOC is modern replacement.",
    },
    {
        "slug": "allmusic",
        "name": "AllMusic (TiVo / Rovi)",
        "category": "Editorial & Classical/Jazz Discography",
        "url": "https://www.allmusic.com",
        "api_type": "Commercial TiVo Music Metadata API",
        "auth_required": 1,
        "free_tier": "Commercial license only",
        "lookup_keys": "AMG/AllMusic ID (mw*/mr*), UPC, Artist/Album/Composition",
        "strengths": "Deep editorial reviews, styles, moods, themes, classical composition catalogs, jazz sidemen credits.",
        "reconciled_live": 0,
        "notes": "Embedded AllMusic URLs + MusicBrainz->AllMusic url-rels cataloged in cross_site_links.",
    },
    {
        "slug": "apple_music",
        "name": "Apple Music / iTunes Search API (+ Apple Music Classical)",
        "category": "Streaming & Storefront Catalog",
        "url": "https://music.apple.com",
        "api_type": "Public iTunes Search/Lookup REST API + Apple Music API (JWT)",
        "auth_required": 0,
        "free_tier": "iTunes Search/Lookup API is free & unauthenticated (~20 req/min); Apple Music API requires Apple Developer token",
        "lookup_keys": "Collection/Track ID, UPC, ISRC (Apple Music API), AMG ID, Artist/Album with regional storefronts (us/tw/jp)",
        "strengths": "Massive global catalog including Taiwanese/Mandopop (tw), Japanese (jp), jazz, and classical releases (Apple acquired Primephonic for Apple Music Classical).",
        "reconciled_live": 1,
        "notes": "Reconciled live via public iTunes Search/Lookup API with US/TW/JP storefront selection.",
    },
    {
        "slug": "deezer",
        "name": "Deezer",
        "category": "Streaming Catalog",
        "url": "https://www.deezer.com",
        "api_type": "Public REST API (JSON)",
        "auth_required": 0,
        "free_tier": "Free & unauthenticated read endpoints (~50 req / 5s)",
        "lookup_keys": "ISRC (/track/isrc:...), Album ID, Track ID, Artist/Album search",
        "strengths": "Fast unauthenticated ISRC-to-Album lookup that exposes UPC/barcodes, label names, release dates, BPM, and full tracklists.",
        "reconciled_live": 1,
        "notes": "Reconciled live via ISRC and album search; discovered UPCs also feed MusicBrainz lookups.",
    },
    {
        "slug": "spotify",
        "name": "Spotify Web API",
        "category": "Streaming Catalog",
        "url": "https://open.spotify.com",
        "api_type": "REST API (OAuth 2.0 Client Credentials)",
        "auth_required": 1,
        "free_tier": "Free developer credentials (rate-limited)",
        "lookup_keys": "ISRC, UPC, EAN, Spotify URI/ID, Artist/Album/Track",
        "strengths": "Near-universal digital streaming catalog, ISRC/UPC resolution, popularity scores.",
        "reconciled_live": 0,
        "notes": "Spotify album URLs harvested from MusicBrainz url-rels; live API requires SPOTIFY_CLIENT_ID/SECRET.",
    },
    {
        "slug": "qobuz",
        "name": "Qobuz",
        "category": "Hi-Res & Classical/Jazz Storefront",
        "url": "https://www.qobuz.com",
        "api_type": "Partner / Undocumented App API",
        "auth_required": 1,
        "free_tier": "Commercial / partner API only",
        "lookup_keys": "Qobuz Track ID (QBZ:TID), Album ID, UPC, Label/Catalog",
        "strengths": "Premier hi-res lossless classical & jazz metadata, digital PDF booklets, rich performer/composer/engineer credits.",
        "reconciled_live": 0,
        "notes": "1,582 files in this library carry QBZ:TID tags; Qobuz URLs from MusicBrainz url-rels also cataloged.",
    },
    {
        "slug": "tidal",
        "name": "TIDAL",
        "category": "Hi-Res Streaming Catalog",
        "url": "https://tidal.com",
        "api_type": "Official REST API (OAuth 2.0)",
        "auth_required": 1,
        "free_tier": "Developer app credentials required",
        "lookup_keys": "ISRC, Barcode/UPC, Album/Track ID",
        "strengths": "Hi-res lossless catalog, Dolby Atmos / FLAC flags, production credits.",
        "reconciled_live": 0,
        "notes": "TIDAL links harvested when present in MusicBrainz url-rels.",
    },
    {
        "slug": "acoustid",
        "name": "AcoustID (Chromaprint)",
        "category": "Audio Fingerprint Registry",
        "url": "https://acoustid.org",
        "api_type": "Public REST API (JSON)",
        "auth_required": 1,
        "free_tier": "Free API key (3 req/sec); open-source fpcalc tool",
        "lookup_keys": "Chromaprint audio fingerprint + duration",
        "strengths": "Identifies completely untagged audio files directly from waveform acoustics and maps them to MusicBrainz Recording IDs.",
        "reconciled_live": 0,
        "notes": "Ideal next step for the remaining untagged FLAC/DSF files (requires fpcalc + free AcoustID API key).",
    },
    {
        "slug": "wikidata",
        "name": "Wikidata",
        "category": "Open Linked Knowledge Graph",
        "url": "https://www.wikidata.org",
        "api_type": "MediaWiki Action API + SPARQL Endpoint",
        "auth_required": 0,
        "free_tier": "Free & Open (CC0)",
        "lookup_keys": "QID, MusicBrainz ID (P434/P436/P5813), Discogs ID (P1953/P1954), AllMusic ID, IMSLP ID, VIAF",
        "strengths": "Cross-walks IDs across MusicBrainz, Discogs, AllMusic, Wikipedia, IMSLP, VIAF, and classical work catalog numbers (BWV, K., Op., Hob.).",
        "reconciled_live": 0,
        "notes": "Wikidata links harvested via MusicBrainz url-rels.",
    },
    {
        "slug": "rateyourmusic",
        "name": "Rate Your Music (RYM / Sonemic)",
        "category": "Community Discography & Genre Taxonomy",
        "url": "https://rateyourmusic.com",
        "api_type": "No Public API",
        "auth_required": 1,
        "free_tier": "Web browsing only (no official API)",
        "lookup_keys": "Release/Master URL, Artist/Album",
        "strengths": "Detailed micro-genre, subgenre, descriptor, and release-issue taxonomy across all eras.",
        "reconciled_live": 0,
        "notes": "RYM links harvested when present in MusicBrainz url-rels.",
    },
    {
        "slug": "lastfm",
        "name": "Last.fm",
        "category": "Social Tagging & Scrobbling Metadata",
        "url": "https://www.last.fm",
        "api_type": "REST API (API key)",
        "auth_required": 1,
        "free_tier": "Free developer API key",
        "lookup_keys": "MBID, Artist + Album / Track",
        "strengths": "Crowd-sourced genre/mood tags, artist bios, similar artists, playcounts.",
        "reconciled_live": 0,
        "notes": "Useful for supplementary folksonomy genre/mood tags.",
    },
    {
        "slug": "secondhandsongs",
        "name": "SecondHandSongs",
        "category": "Works & Cover Performances Database",
        "url": "https://secondhandsongs.com",
        "api_type": "REST API (API key)",
        "auth_required": 1,
        "free_tier": "Commercial / approved API key",
        "lookup_keys": "ISRC, Work/Performance/Release ID, Artist/Title",
        "strengths": "Authoritative database of jazz standards, original compositions, cover versions, and songwriters.",
        "reconciled_live": 0,
        "notes": "Especially strong for jazz standards (Bill Evans, Diana Krall, Keith Jarrett, Dave Brubeck).",
    },
    {
        "slug": "openopus",
        "name": "OpenOpus",
        "category": "Classical Composer & Work Catalog",
        "url": "https://openopus.org",
        "api_type": "Public REST JSON API",
        "auth_required": 0,
        "free_tier": "Free & Open (GPL/open data)",
        "lookup_keys": "Composer name, Epoch, Work title / Opus / Catalog number",
        "strengths": "Clean structured hierarchy of classical composers, epochs (Baroque/Classical/Romantic/etc.), and canonical work titles.",
        "reconciled_live": 0,
        "notes": "Verified reachable; great for normalizing classical COMPOSER / WORK / EPOCH tags.",
    },
    {
        "slug": "imslp",
        "name": "IMSLP (Petrucci Music Library)",
        "category": "Classical Works & Score Authority",
        "url": "https://imslp.org",
        "api_type": "MediaWiki API",
        "auth_required": 0,
        "free_tier": "Free & Open",
        "lookup_keys": "Composer, Work Title, Catalog Number (BWV, K., Op., D., S., RV, Hob.)",
        "strengths": "Authoritative classical work instrumentation, key signatures, movement lists, composition dates, and opus numbers.",
        "reconciled_live": 0,
        "notes": "Ideal authority for standardizing classical WORK and MOVEMENT tags.",
    },
    {
        "slug": "hraudio",
        "name": "HRAudio.net (formerly SA-CD.net)",
        "category": "SACD & Hi-Res Audiophile Database",
        "url": "https://www.hraudio.net",
        "api_type": "Web Only (No Public API)",
        "auth_required": 0,
        "free_tier": "Free web catalog",
        "lookup_keys": "Catalog Number, Label, Composer/Performer, SACD/DSD Title",
        "strengths": "Definitive catalog of Hybrid SACD, SHM-SACD, Single-Layer SACD, and DSD releases (channel configs, mastering engineers, transfer notes).",
        "reconciled_live": 0,
        "notes": "Directly relevant to the 358 DSF/DSD files in this library (e.g., Esoteric / DG / Blue Note flat transfers).",
    },
    {
        "slug": "prestomusic",
        "name": "Presto Music",
        "category": "Classical & Jazz Specialist Catalog",
        "url": "https://www.prestomusic.com",
        "api_type": "Web Storefront (No Public API)",
        "auth_required": 0,
        "free_tier": "Free web browsing",
        "lookup_keys": "Label, Catalog Number (e.g. DG 4794631), Composer, Work, Conductor",
        "strengths": "Best-in-class classical & jazz release details: recording dates/venues, soloists, orchestras, conductors, box-set disc breakdowns.",
        "reconciled_live": 0,
        "notes": "Particularly valuable for Deutsche Grammophon, Decca, Philips, EMI/Warner Classics box sets.",
    },
    {
        "slug": "muziekweb",
        "name": "Muziekweb (Netherlands Music Library)",
        "category": "Library & Classical/Jazz Authority",
        "url": "https://www.muziekweb.nl",
        "api_type": "Partner REST API",
        "auth_required": 1,
        "free_tier": "Partner/library API key; free web search",
        "lookup_keys": "Barcode, Catalog Number, Muziekweb Album/Track ID, Composer/Performer",
        "strengths": "Librarian-curated classical & jazz metadata linking uniform work titles, ensembles, instruments, and recording years.",
        "reconciled_live": 0,
        "notes": "Frequently linked from MusicBrainz and Wikidata classical entries.",
    },
    {
        "slug": "jazzdisco",
        "name": "JazzDisco.org / The Jazz Discography (Tom Lord)",
        "category": "Jazz Session Discography",
        "url": "https://www.jazzdisco.org",
        "api_type": "Web Reference (Tom Lord is subscription)",
        "auth_required": 0,
        "free_tier": "JazzDisco.org free web; Lord Jazz Discography paid subscription",
        "lookup_keys": "Artist, Label (Blue Note, Verve, Riverside, ECM, Impulse!), Session Date, Matrix",
        "strengths": "Exact recording dates, studios/venues, full sidemen lineups and instruments for classic jazz sessions.",
        "reconciled_live": 0,
        "notes": "Essential for jazz albums in this library (Bill Evans, Kenny Burrell, Miles Davis, Keith Jarrett, Dave Brubeck, Stan Getz).",
    },
    {
        "slug": "isrc_ifpi",
        "name": "IFPI / SoundExchange ISRC Search",
        "category": "Official Recording Identifier Registry",
        "url": "https://isrcsearch.ifpi.org",
        "api_type": "Web Search Portal (SoundExchange / IFPI)",
        "auth_required": 0,
        "free_tier": "Free web search (no open bulk API)",
        "lookup_keys": "ISRC, Artist, Recording Title",
        "strengths": "Authoritative recording-level ISRC registry across major labels.",
        "reconciled_live": 0,
        "notes": "3,108 files in this library already have ISRCs; MusicBrainz and Deezer provide programmatic ISRC resolution.",
    },
    {
        "slug": "vgmdb",
        "name": "VGMdb",
        "category": "Soundtrack / Anime / Game Discography",
        "url": "https://vgmdb.net",
        "api_type": "Web (community unofficial API vgmdb.info)",
        "auth_required": 0,
        "free_tier": "Free web catalog",
        "lookup_keys": "Catalog Number, Barcode, Album Title (JP/EN)",
        "strengths": "Exhaustive Japanese soundtrack, anime, and Studio Ghibli/Joe Hisaishi credits and pressing data.",
        "reconciled_live": 0,
        "notes": "Relevant to Joe Hisaishi and Japanese/film soundtrack albums.",
    },
    {
        "slug": "kkbox",
        "name": "KKBOX Open API",
        "category": "East Asian / Taiwanese Streaming Catalog",
        "url": "https://www.kkbox.com",
        "api_type": "REST API (OAuth 2.0 Client Credentials)",
        "auth_required": 1,
        "free_tier": "Free developer credentials (territory: TW/HK/JP/SG/MY)",
        "lookup_keys": "Album/Track/Artist search (Traditional Chinese / Japanese / English)",
        "strengths": "Strongest Traditional Chinese / Taiwanese catalog (林生祥, 蔡琴, 羅大佑, 伍佰, 陳明章, 王菲, 表演工作坊).",
        "reconciled_live": 0,
        "notes": "Best future API for Taiwanese/Mandopop enrichment alongside Apple Music TW storefront.",
    },
    {
        "slug": "netease_qq",
        "name": "NetEase Cloud Music / QQ Music",
        "category": "Greater China Streaming Catalogs",
        "url": "https://music.163.com",
        "api_type": "Commercial / Private APIs",
        "auth_required": 1,
        "free_tier": "Web/app only (no official open public API)",
        "lookup_keys": "Artist/Album/Track (Chinese / Japanese / Classical)",
        "strengths": "Broad Chinese/Hong Kong/Taiwanese indie, folk, traditional Chinese orchestral (彭修文, 劉星, 香港中樂團), and Cantopop/Mandopop metadata.",
        "reconciled_live": 0,
        "notes": "Valuable manual/reference source for Chinese orchestral and Mandopop releases absent from Western catalogs.",
    },
    {
        "slug": "youtube_music",
        "name": "YouTube Music / YouTube Data API v3",
        "category": "Streaming & Video Catalog",
        "url": "https://music.youtube.com",
        "api_type": "YouTube Data API v3 (Google Cloud API Key; no official YT Music API)",
        "auth_required": 1,
        "free_tier": "10,000 quota units/day (~100 search.list calls/day); no official YouTube Music API",
        "lookup_keys": "Video/Playlist ID (OLAK5uy_...), Channel/Topic, Free-text search",
        "strengths": "Official label-delivered 'Topic' Art Tracks cover some niche/East Asian/out-of-print releases missing elsewhere, but API v3 lacks structured album/track/composer/barcode/ISRC metadata.",
        "reconciled_live": 0,
        "notes": "Verified music.youtube.com links harvested automatically from MusicBrainz url-rels; not recommended as a primary tag source due to noisy search and lack of structured discography fields.",
    },
    {
        "slug": "oricon_tower",
        "name": "Tower Records Japan / CDJapan / Oricon",
        "category": "Japanese Physical Release Catalogs",
        "url": "https://tower.jp",
        "api_type": "Web Storefront / Commercial Data",
        "auth_required": 0,
        "free_tier": "Free web search",
        "lookup_keys": "JAN Barcode (4988...), Japanese Catalog Number (UCCG-, PROC-, JBCJ-, etc.)",
        "strengths": "Authoritative Japanese CD/SACD/SHM-CD/Vinyl editions, Japanese jazz (Tsuyoshi Yamamoto, Kazuo Yashiro, Ayako Hosokawa), and J-Pop (ZARD).",
        "reconciled_live": 0,
        "notes": "High relevance for Japanese audiophile jazz and ZARD vinyl/CD releases in this library.",
    },
    {
        "slug": "auction_global",
        "name": "eBay / Popsike / CDandLP / MusicStack",
        "category": "Auction & Secondhand Physical Media",
        "url": "https://www.popsike.com",
        "api_type": "Web Search / eBay Browse API (OAuth)",
        "auth_required": 1,
        "free_tier": "Web search free; eBay Browse API requires developer OAuth",
        "lookup_keys": "Catalog Number, Barcode, Matrix/Runout, Pressings, Artist + Album + LP/CD/SACD",
        "strengths": "Surfaces out-of-print LP, SACD, box-set, and promo pressings via seller tracklists, matrix numbers, and tray-card photos; Popsike archives historical rare vinyl auctions.",
        "reconciled_live": 0,
        "notes": "Used as last-resort web search fallback for rare/out-of-print physical media; seller-entered text requires verification against track count & durations.",
    },
    {
        "slug": "auction_jp",
        "name": "Yahoo! Auctions JP / Mercari JP / Disk Union / Suruga-ya",
        "category": "Auction & Secondhand Physical Media (Japan)",
        "url": "https://diskunion.net",
        "api_type": "Web Search Only",
        "auth_required": 0,
        "free_tier": "Free web search",
        "lookup_keys": "JAN Barcode, Japanese Catalog Number (TBM-, UCCG-, ESSG-, etc.), Obi strip text",
        "strengths": "Unmatched source for out-of-print Japanese audiophile jazz, Esoteric/SHM-SACD, Three Blind Mice, and classical Japan-only editions with Obi details.",
        "reconciled_live": 0,
        "notes": "Valuable fallback for Japanese jazz and audiophile DSD/SACD editions absent from streaming.",
    },
    {
        "slug": "auction_tw",
        "name": "Ruten (露天) / Yahoo! Auctions TW / Chia Chia (佳佳) / Books.com.tw (博客來)",
        "category": "Auction & Secondhand Physical Media (Taiwan / Greater China)",
        "url": "https://www.ccr.com.tw",
        "api_type": "Web Search Only",
        "auth_required": 0,
        "free_tier": "Free web search",
        "lookup_keys": "Chinese Album/Artist Title, Taiwanese Label Catalog Number, EAN/ISBN",
        "strengths": "Often the only surviving source for out-of-print 1980s–2000s Taiwanese CDs, Crystal/Magic Stone/Rock Records pressings, Hugo/ROI Chinese orchestral CDs, and stage/crosstalk sets.",
        "reconciled_live": 0,
        "notes": "Key fallback for Taiwanese/Chinese physical albums (陳明章, 許景淳, 表演工作坊, 彭修文, 劉星, 黃大旺).",
    },
]

# ---------- Text normalization & fuzzy scoring helpers ----------

CJK_RE = re.compile(r"[\u4e00-\u9fff\u3400-\u4dbf]")
JP_KANA_RE = re.compile(r"[\u3040-\u309f\u30a0-\u30ff]")
DISC_LEAF_RE = re.compile(r"^(cd|disc|disk)\s*\d+$", re.I)
FOLDER_CATNO_RE = re.compile(r"^(\d{7,10})\s*-\s*(.+)$")
DISC_SUFFIX_RE = re.compile(
    r"(\s*[\[\(]?\s*(disc|disk|cd)\s*\d+(\s*of\s*\d+)?\s*[\]\)]?\s*$|\s+cd\d+$)", re.I
)
BRACKET_NOISE_RE = re.compile(
    r"\s*[\(\[](remaster(ed)?|flat transfer.*|original.*|bonus.*|deluxe.*|expanded.*|live|mono|stereo|sacd|shm.*|2cd|3cd|vinyl.*|ep|\d{4}\s*remaster.*)[\)\]]",
    re.I,
)


def strip_accents(text: str) -> str:
    nfkd = unicodedata.normalize("NFKD", text)
    return "".join(ch for ch in nfkd if not unicodedata.combining(ch))


def norm_text(text: str | None) -> str:
    if not text:
        return ""
    s = unicodedata.normalize("NFKC", text)
    s = strip_accents(s).lower()
    s = s.replace("&", " and ")
    s = re.sub(r"[^\w\u4e00-\u9fff\u3040-\u30ff]+", " ", s)
    return " ".join(s.split())


def clean_album_for_search(album: str | None) -> str:
    if not album:
        return ""
    s = unicodedata.normalize("NFKC", album).strip()
    s = DISC_SUFFIX_RE.sub("", s).strip()
    s = BRACKET_NOISE_RE.sub("", s).strip()
    s = re.sub(r"\s+", " ", s)
    return s


def clean_artist_for_search(artist: str | None) -> str:
    if not artist:
        return ""
    s = unicodedata.normalize("NFKC", artist).strip()
    # Handle multi-line Qobuz artist tags like "Sviatoslav Richter, MainArtist\nFranz Schubert, Composer"
    lines = [ln.strip() for ln in re.split(r"[\r\n]+", s) if ln.strip()]
    if len(lines) > 1:
        main_lines = [ln for ln in lines if "MainArtist" in ln]
        chosen = main_lines[0] if main_lines else lines[0]
        s = re.sub(r",\s*(MainArtist|Composer|Conductor|Performer|MusicPublisher|Artist).*$", "", chosen, flags=re.I)
    # Remove role parentheticals like "(piano)", "(violin)", "(baritone)"
    s = re.sub(r"\([^)]{1,30}\)", "", s)
    # Take first primary artist if super long semicolon/comma list
    parts = [p.strip() for p in re.split(r"[;]", s) if p.strip()]
    if parts:
        s = parts[0]
    s = re.sub(r"\s+", " ", s).strip(" ,;-")
    return s


def norm_barcode(bc: str | None) -> str:
    if not bc:
        return ""
    digits = re.sub(r"\D+", "", bc)
    return digits.lstrip("0") if digits else ""


def text_similarity(a: str | None, b: str | None) -> float:
    na, nb = norm_text(a), norm_text(b)
    if not na or not nb:
        return 0.0
    if na == nb:
        return 1.0
    seq = difflib.SequenceMatcher(None, na, nb).ratio()
    ta, tb = set(na.split()), set(nb.split())
    if ta and tb:
        jacc = len(ta & tb) / len(ta | tb)
        # Containment bonus when one is a classical subtitle extension of the other
        contain = len(ta & tb) / min(len(ta), len(tb))
        return max(seq, 0.55 * jacc + 0.45 * contain)
    return seq


def parse_year(date_str: str | None) -> int | None:
    if not date_str:
        return None
    m = re.search(r"\b(19\d{2}|20\d{2})\b", str(date_str))
    return int(m.group(1)) if m else None


def score_candidate(
    local_album: str | None,
    local_artist: str | None,
    local_tracks: int,
    local_year: int | None,
    remote_album: str | None,
    remote_artist: str | None,
    remote_tracks: int | None,
    remote_year: int | None,
) -> float:
    alb_sim = text_similarity(clean_album_for_search(local_album), clean_album_for_search(remote_album))
    art_sim = text_similarity(clean_artist_for_search(local_artist), clean_artist_for_search(remote_artist))
    # Classical albums often put composer in album title and artist in album or vice versa
    combined_local = f"{clean_artist_for_search(local_artist)} {clean_album_for_search(local_album)}"
    combined_remote = f"{clean_artist_for_search(remote_artist)} {clean_album_for_search(remote_album)}"
    comb_sim = text_similarity(combined_local, combined_remote)

    track_score = 0.5
    if remote_tracks and local_tracks:
        if remote_tracks == local_tracks:
            track_score = 1.0
        elif abs(remote_tracks - local_tracks) <= 2:
            track_score = 0.85
        elif remote_tracks > local_tracks and remote_tracks % max(1, local_tracks) == 0:
            track_score = 0.75
        else:
            ratio = min(remote_tracks, local_tracks) / max(remote_tracks, local_tracks)
            track_score = 0.2 + 0.6 * ratio

    year_score = 0.5
    if local_year and remote_year:
        diff = abs(local_year - remote_year)
        if diff == 0:
            year_score = 1.0
        elif diff <= 2:
            year_score = 0.85
        elif diff <= 10:
            year_score = 0.6
        else:
            year_score = 0.35

    base = 0.48 * alb_sim + 0.27 * art_sim + 0.15 * track_score + 0.10 * year_score
    alt = 0.72 * comb_sim + 0.18 * track_score + 0.10 * year_score
    # Guard against matching an unrelated album by the same artist just because artist + track count match
    final = max(base, alt)
    if alb_sim < 0.25 and comb_sim < 0.45:
        final = min(final, 0.45)
    return round(min(1.0, final), 4)


def confidence_tier(score: float, exact: bool = False) -> str:
    if exact or score >= 0.94:
        return "exact_id" if exact else "high"
    if score >= 0.78:
        return "high"
    if score >= 0.62:
        return "medium"
    if score >= 0.50:
        return "low"
    return "none"


# ---------- Polite cached HTTP client with per-host rate limiting ----------

class CachedRateLimitedHTTP:
    def __init__(self, cache_path: Path, min_intervals: dict[str, float]) -> None:
        self.cache_path = cache_path
        self.min_intervals = min_intervals
        self._host_locks: dict[str, threading.Lock] = defaultdict(threading.Lock)
        self._last_req: dict[str, float] = {}
        self._db_lock = threading.Lock()
        self.stats = defaultdict(int)

        self.conn = sqlite3.connect(str(cache_path), check_same_thread=False)
        self.conn.execute("""
            CREATE TABLE IF NOT EXISTS http_cache (
                url TEXT PRIMARY KEY,
                status INTEGER NOT NULL,
                body TEXT,
                fetched_at TEXT NOT NULL
            )
        """)
        self.conn.commit()

    def close(self) -> None:
        with self._db_lock:
            self.conn.commit()
            self.conn.close()

    def get_json(
        self,
        url: str,
        headers: dict[str, str] | None = None,
        retries: int = 3,
        timeout: int = 20,
    ) -> tuple[int, Any]:
        with self._db_lock:
            row = self.conn.execute("SELECT status, body FROM http_cache WHERE url = ?", (url,)).fetchone()
        if row is not None:
            self.stats["cache_hit"] += 1
            status, body = row
            if status == 200 and body:
                try:
                    return status, json.loads(body)
                except json.JSONDecodeError:
                    return status, None
            return status, None

        host = urllib.parse.urlparse(url).netloc.lower()
        min_gap = self.min_intervals.get(host, 1.0)
        req_headers = {"User-Agent": USER_AGENT, "Accept": "application/json"}
        if headers:
            req_headers.update(headers)

        last_status = 0
        for attempt in range(retries):
            with self._host_locks[host]:
                now = time.monotonic()
                elapsed = now - self._last_req.get(host, 0.0)
                if elapsed < min_gap:
                    time.sleep(min_gap - elapsed)
                # Record start time so true rate stays <= 1/min_gap without wasting full RTT on top
                self._last_req[host] = time.monotonic()

            try:
                req = urllib.request.Request(url, headers=req_headers)
                with urllib.request.urlopen(req, timeout=timeout) as resp:
                    raw = resp.read().decode("utf-8", errors="replace")
                    status = resp.status
                    data = json.loads(raw)
                    # Deezer returns HTTP 200 with {"error": {"code": 4, "message": "Quota limit exceeded"}}
                    if host == "api.deezer.com" and isinstance(data, dict) and data.get("error", {}).get("code") == 4:
                        self.stats["deezer_quota_retry"] += 1
                        time.sleep(2.0 * (attempt + 1))
                        continue
                    with self._db_lock:
                        self.conn.execute(
                            "INSERT OR REPLACE INTO http_cache (url, status, body, fetched_at) VALUES (?, ?, ?, ?)",
                            (url, status, raw, dt.datetime.now(dt.timezone.utc).isoformat()),
                        )
                        self.conn.commit()
                    self.stats[f"live_200_{host}"] += 1
                    return status, data
            except urllib.error.HTTPError as e:
                last_status = e.code
                if e.code in (429, 503, 502, 504) or (host == "itunes.apple.com" and e.code == 403):
                    with self._host_locks[host]:
                        self._last_req[host] = time.monotonic()
                    self.stats[f"retry_{e.code}_{host}"] += 1
                    backoff = (3.5 if host == "itunes.apple.com" else 1.8) * (2 ** attempt)
                    time.sleep(min(backoff, 20.0))
                    continue
                if e.code == 404:
                    with self._db_lock:
                        self.conn.execute(
                            "INSERT OR REPLACE INTO http_cache (url, status, body, fetched_at) VALUES (?, ?, ?, ?)",
                            (url, 404, "", dt.datetime.now(dt.timezone.utc).isoformat()),
                        )
                        self.conn.commit()
                    self.stats[f"live_404_{host}"] += 1
                    return 404, None
                self.stats[f"err_{e.code}_{host}"] += 1
                return e.code, None
            except Exception:
                self.stats[f"exc_{host}"] += 1
                time.sleep(1.5 * (attempt + 1))

        return last_status, None


# ---------- URL classification for MusicBrainz url-rels ----------

def classify_url_site(url: str) -> tuple[str, str | None]:
    """Return (site_slug, extracted_external_id)."""
    u = url.strip()
    low = u.lower()
    if "discogs.com/" in low:
        m = re.search(r"discogs\.com/(release|master)/(\d+)", low)
        return "discogs", (f"{m.group(1)}/{m.group(2)}" if m else None)
    if "musicbrainz.org/" in low:
        m = re.search(r"musicbrainz\.org/(release(?:-group)?)/([0-9a-f-]{36})", low)
        return "musicbrainz", (m.group(2) if m else None)
    if "allmusic.com/" in low:
        m = re.search(r"allmusic\.com/.*/((?:mw|mr|mc|mn)\d+)", low)
        return "allmusic", (m.group(1) if m else None)
    if "open.spotify.com/" in low:
        m = re.search(r"open\.spotify\.com/(album|track)/([A-Za-z0-9]+)", u)
        return "spotify", (m.group(2) if m else None)
    if "deezer.com/" in low:
        m = re.search(r"deezer\.com/(?:[a-z]{2}/)?(album|track)/(\d+)", low)
        return "deezer", (m.group(2) if m else None)
    if "music.apple.com/" in low or "itunes.apple.com/" in low:
        m = re.search(r"/(?:album|id)[^0-9]*(\d{6,})", low)
        return "apple_music", (m.group(1) if m else None)
    if "qobuz.com/" in low:
        m = re.search(r"qobuz\.com/.*/([a-z0-9]{10,})", low)
        return "qobuz", (m.group(1) if m else None)
    if "tidal.com/" in low:
        m = re.search(r"tidal\.com/.*/(\d+)", low)
        return "tidal", (m.group(1) if m else None)
    if "wikidata.org/" in low:
        m = re.search(r"(Q\d+)", u)
        return "wikidata", (m.group(1) if m else None)
    if "amazon." in low:
        m = re.search(r"/(?:dp|gp/product)/([A-Z0-9]{10})", u)
        return "amazon", (m.group(1) if m else None)
    if "rateyourmusic.com/" in low:
        return "rateyourmusic", None
    if "hraudio.net/" in low or "sa-cd.net/" in low:
        m = re.search(r"showtitle\.php\?title=(\d+)", low)
        return "hraudio", (m.group(1) if m else None)
    if "youtube.com/" in low or "music.youtube.com/" in low:
        return "youtube_music", None
    if "bandcamp.com/" in low:
        return "bandcamp", None
    if "vgmdb.net/" in low:
        m = re.search(r"vgmdb\.net/album/(\d+)", low)
        return "vgmdb", (m.group(1) if m else None)
    if "deutschegrammophon.com/" in low or "deccaclassics.com/" in low or "ecmrecords.com/" in low or "naxos.com/" in low:
        return "official_label", None
    if "musik-sammler.de/" in low or "secondhandsongs.com/" in low or "muziekweb.nl/" in low:
        host = urllib.parse.urlparse(low).netloc.replace("www.", "")
        return host.split(".")[0], None
    return "other_web", None


# ---------- Schema setup in music_catalog.db ----------

RECON_SCHEMA_SQL = """
DROP VIEW IF EXISTS v_enrichment_opportunities;
DROP VIEW IF EXISTS v_reconciliation_discrepancies;
DROP VIEW IF EXISTS v_cross_site_ids;
DROP VIEW IF EXISTS v_album_reconciliation;

DROP TABLE IF EXISTS reconciliation_diffs;
DROP TABLE IF EXISTS track_reconciliation;
DROP TABLE IF EXISTS cross_site_links;
DROP TABLE IF EXISTS catalog_matches;
DROP TABLE IF EXISTS albums;
DROP TABLE IF EXISTS catalog_sites;

CREATE TABLE catalog_sites (
    slug                TEXT PRIMARY KEY,
    name                TEXT NOT NULL,
    category            TEXT NOT NULL,
    url                 TEXT NOT NULL,
    api_type            TEXT NOT NULL,
    auth_required       INTEGER NOT NULL,
    free_tier           TEXT NOT NULL,
    lookup_keys         TEXT NOT NULL,
    strengths           TEXT NOT NULL,
    reconciled_live     INTEGER NOT NULL DEFAULT 0,
    notes               TEXT
);

CREATE TABLE albums (
    id                      INTEGER PRIMARY KEY AUTOINCREMENT,
    dir_path                TEXT NOT NULL UNIQUE,
    top_dir                 TEXT NOT NULL,
    release_group_key       TEXT NOT NULL,
    is_podcast              INTEGER NOT NULL DEFAULT 0,
    track_count             INTEGER NOT NULL,
    group_track_count       INTEGER NOT NULL,
    total_duration_sec      REAL,
    formats                 TEXT,
    tag_origin              TEXT,
    local_album             TEXT,
    local_albumartist       TEXT,
    local_artist            TEXT,
    local_composer          TEXT,
    local_date              TEXT,
    local_genre             TEXT,
    local_label             TEXT,
    local_catno             TEXT,
    local_barcode           TEXT,
    folder_catno            TEXT,
    sample_isrcs_json       TEXT NOT NULL DEFAULT '[]',
    embedded_mb_albumid     TEXT,
    embedded_mb_rgid        TEXT,
    embedded_mb_discid      TEXT,
    embedded_discogs_id     TEXT,
    embedded_discogs_url    TEXT,
    embedded_allmusic_url   TEXT,
    embedded_cddb_id        TEXT,
    embedded_cddb_toc       TEXT,
    embedded_qbz_tid        TEXT,
    embedded_asin           TEXT,
    query_artist            TEXT,
    query_album             TEXT,
    is_cjk                  INTEGER NOT NULL DEFAULT 0,
    is_japanese             INTEGER NOT NULL DEFAULT 0,
    reconciled_status       TEXT NOT NULL DEFAULT 'pending',
    best_source             TEXT,
    best_score              REAL,
    matched_sources_json    TEXT NOT NULL DEFAULT '[]',
    mb_release_id           TEXT,
    mb_release_group_id     TEXT,
    discogs_url             TEXT,
    deezer_album_id         TEXT,
    itunes_collection_id    TEXT,
    allmusic_url            TEXT,
    spotify_url             TEXT,
    wikidata_url            TEXT,
    qobuz_url               TEXT
);

CREATE TABLE catalog_matches (
    id                  INTEGER PRIMARY KEY AUTOINCREMENT,
    album_id            INTEGER NOT NULL REFERENCES albums(id) ON DELETE CASCADE,
    source              TEXT NOT NULL,
    match_method        TEXT NOT NULL,
    confidence_score    REAL NOT NULL,
    confidence_tier     TEXT NOT NULL,
    remote_id           TEXT,
    remote_secondary_id TEXT,
    remote_url          TEXT,
    remote_title        TEXT,
    remote_artist       TEXT,
    remote_date         TEXT,
    remote_country      TEXT,
    remote_label        TEXT,
    remote_catno        TEXT,
    remote_barcode      TEXT,
    remote_genre        TEXT,
    remote_track_count  INTEGER,
    remote_disc_count   INTEGER,
    remote_format       TEXT,
    remote_status       TEXT,
    tracks_json         TEXT,
    urls_json           TEXT,
    matched_at          TEXT NOT NULL,
    UNIQUE(album_id, source)
);

CREATE TABLE cross_site_links (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    album_id        INTEGER NOT NULL REFERENCES albums(id) ON DELETE CASCADE,
    site_slug       TEXT NOT NULL,
    external_id     TEXT,
    url             TEXT,
    provenance      TEXT NOT NULL,
    UNIQUE(album_id, site_slug, external_id, url)
);

CREATE TABLE track_reconciliation (
    id                  INTEGER PRIMARY KEY AUTOINCREMENT,
    file_id             INTEGER NOT NULL REFERENCES files(id) ON DELETE CASCADE,
    album_id            INTEGER NOT NULL REFERENCES albums(id) ON DELETE CASCADE,
    source              TEXT NOT NULL,
    match_method        TEXT NOT NULL,
    title_similarity    REAL,
    duration_delta_sec  REAL,
    local_title         TEXT,
    remote_title        TEXT,
    local_track         TEXT,
    remote_track        INTEGER,
    remote_disc         INTEGER,
    remote_recording_id TEXT,
    remote_isrc         TEXT,
    status              TEXT NOT NULL,
    UNIQUE(file_id)
);

CREATE TABLE reconciliation_diffs (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    album_id        INTEGER NOT NULL REFERENCES albums(id) ON DELETE CASCADE,
    source          TEXT NOT NULL,
    field_name      TEXT NOT NULL,
    local_value     TEXT,
    remote_value    TEXT,
    status          TEXT NOT NULL,
    note            TEXT
);

CREATE INDEX idx_albums_group ON albums(release_group_key);
CREATE INDEX idx_albums_status ON albums(reconciled_status);
CREATE INDEX idx_catalog_matches_album ON catalog_matches(album_id, source);
CREATE INDEX idx_catalog_matches_tier ON catalog_matches(source, confidence_tier);
CREATE INDEX idx_cross_site_album ON cross_site_links(album_id);
CREATE INDEX idx_cross_site_slug ON cross_site_links(site_slug);
CREATE INDEX idx_track_recon_album ON track_reconciliation(album_id);
CREATE INDEX idx_track_recon_status ON track_reconciliation(status);
CREATE INDEX idx_recon_diffs_album ON reconciliation_diffs(album_id);
CREATE INDEX idx_recon_diffs_status ON reconciliation_diffs(field_name, status);

CREATE VIEW v_album_reconciliation AS
SELECT
    a.id AS album_id,
    a.dir_path,
    a.track_count,
    a.formats,
    a.tag_origin,
    a.reconciled_status,
    a.best_source,
    a.best_score,
    a.matched_sources_json,
    a.local_album,
    a.local_albumartist,
    a.local_artist,
    a.local_date,
    a.local_barcode,
    a.local_catno,
    a.mb_release_id,
    a.discogs_url,
    a.deezer_album_id,
    a.itunes_collection_id,
    a.allmusic_url,
    a.spotify_url,
    mb.remote_title AS mb_title,
    mb.remote_artist AS mb_artist,
    mb.remote_date AS mb_date,
    mb.remote_label AS mb_label,
    mb.remote_catno AS mb_catno,
    mb.remote_barcode AS mb_barcode,
    mb.confidence_tier AS mb_tier,
    mb.match_method AS mb_method,
    dz.remote_title AS dz_title,
    dz.remote_artist AS dz_artist,
    dz.remote_barcode AS dz_upc,
    dz.remote_label AS dz_label,
    dz.confidence_tier AS dz_tier,
    it.remote_title AS itunes_title,
    it.remote_artist AS itunes_artist,
    it.remote_genre AS itunes_genre,
    it.confidence_tier AS itunes_tier,
    dc.remote_id AS discogs_release_id,
    dc.remote_title AS discogs_title,
    dc.remote_artist AS discogs_artist,
    dc.remote_label AS discogs_label,
    dc.remote_catno AS discogs_catno,
    dc.remote_genre AS discogs_genre,
    dc.remote_format AS discogs_format,
    dc.confidence_tier AS discogs_tier,
    dc.match_method AS discogs_method
FROM albums a
LEFT JOIN catalog_matches mb ON mb.album_id = a.id AND mb.source = 'musicbrainz'
LEFT JOIN catalog_matches dc ON dc.album_id = a.id AND dc.source = 'discogs'
LEFT JOIN catalog_matches dz ON dz.album_id = a.id AND dz.source = 'deezer'
LEFT JOIN catalog_matches it ON it.album_id = a.id AND it.source = 'itunes'
ORDER BY a.dir_path;

CREATE VIEW v_cross_site_ids AS
SELECT
    a.dir_path,
    a.local_album,
    c.site_slug,
    c.external_id,
    c.url,
    c.provenance
FROM cross_site_links c
JOIN albums a ON a.id = c.album_id
ORDER BY a.dir_path, c.site_slug;

CREATE VIEW v_reconciliation_discrepancies AS
SELECT
    a.dir_path,
    a.tag_origin,
    d.source,
    d.field_name,
    d.status,
    d.local_value,
    d.remote_value,
    d.note
FROM reconciliation_diffs d
JOIN albums a ON a.id = d.album_id
WHERE d.status IN ('mismatch', 'missing_local')
ORDER BY d.status, d.field_name, a.dir_path;

CREATE VIEW v_enrichment_opportunities AS
SELECT
    a.dir_path,
    a.track_count,
    a.formats,
    a.tag_origin,
    a.reconciled_status,
    a.best_source,
    a.best_score,
    SUM(CASE WHEN d.status = 'missing_local' THEN 1 ELSE 0 END) AS missing_fields_available,
    SUM(CASE WHEN d.status = 'mismatch' THEN 1 ELSE 0 END) AS conflicting_fields,
    GROUP_CONCAT(CASE WHEN d.status = 'missing_local' THEN d.field_name END, ', ') AS enrichable_fields,
    GROUP_CONCAT(CASE WHEN d.status = 'mismatch' THEN d.field_name END, ', ') AS conflict_fields
FROM albums a
LEFT JOIN reconciliation_diffs d ON d.album_id = a.id
WHERE a.is_podcast = 0
GROUP BY a.id
ORDER BY missing_fields_available DESC, conflicting_fields DESC, a.dir_path;
"""


# ---------- Build local album inventory from music_catalog.db ----------

def parse_query_from_path(dir_path: str) -> tuple[str, str]:
    """Infer (artist, album) from folder path for untagged or path-only directories."""
    parts = dir_path.split("/")
    if len(parts) >= 2 and DISC_LEAF_RE.match(parts[-1]):
        parts = parts[:-1]

    if len(parts) >= 2:
        artist_part = parts[0]
        album_part = parts[-1]
        # Strip leading year prefix like "1989-" or "CD10_"
        album_part = re.sub(r"^(19\d{2}|20\d{2})\s*-\s*", "", album_part)
        album_part = re.sub(r"^CD\d+(?:[–-]\d+)?[_ ]+", "", album_part, flags=re.I)
        if artist_part.lower() == "compilations":
            artist_part = ""
    else:
        single = parts[0]
        m = FOLDER_CATNO_RE.match(single)
        if m:
            single = m.group(2)
        if " - " in single:
            artist_part, album_part = single.split(" - ", 1)
        else:
            artist_part, album_part = "", single

    artist_part = artist_part.replace("_", " ").strip(" -")
    album_part = clean_album_for_search(album_part.replace("_", " "))
    return artist_part, album_part


def build_albums_table(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    cur = conn.cursor()
    # Populate catalog_sites
    cur.executemany(
        """
        INSERT INTO catalog_sites
            (slug, name, category, url, api_type, auth_required, free_tier, lookup_keys, strengths, reconciled_live, notes)
        VALUES
            (:slug, :name, :category, :url, :api_type, :auth_required, :free_tier, :lookup_keys, :strengths, :reconciled_live, :notes)
        """,
        CATALOG_SITES,
    )

    dir_rows = cur.execute("""
        SELECT
            f.dir_path,
            f.top_dir,
            COUNT(*) AS track_count,
            SUM(COALESCE(f.duration_sec, 0)) AS total_duration_sec,
            GROUP_CONCAT(DISTINCT f.audio_format) AS formats,
            CASE
                WHEN SUM(CASE WHEN f.native_tag_count > 0 THEN 1 ELSE 0 END) > 0
                     AND SUM(CASE WHEN f.foreign_tag_count > 0 THEN 1 ELSE 0 END) > 0 THEN 'native+foreign'
                WHEN SUM(CASE WHEN f.native_tag_count > 0 THEN 1 ELSE 0 END) > 0 THEN 'native'
                WHEN SUM(CASE WHEN f.foreign_tag_count > 0 THEN 1 ELSE 0 END) > 0 THEN 'foreign_only'
                ELSE 'untagged'
            END AS tag_origin
        FROM files f
        WHERE f.is_audio = 1
        GROUP BY f.dir_path
        ORDER BY f.dir_path
    """).fetchall()

    # Pre-load summary tags and special external IDs per dir_path
    summary_by_dir: dict[str, dict[str, Any]] = {}
    for r in cur.execute("""
        SELECT
            dir_path,
            MIN(album) AS local_album,
            MIN(albumartist) AS local_albumartist,
            MIN(artist) AS local_artist,
            MIN(composer) AS local_composer,
            MIN(date) AS local_date,
            MIN(genre) AS local_genre,
            MIN(label) AS local_label,
            MIN(catalognumber) AS local_catno,
            MIN(barcode) AS local_barcode,
            MIN(musicbrainz_albumid) AS mb_albumid,
            MIN(discogs_release_id) AS dc_id
        FROM v_audio_summary
        GROUP BY dir_path
    """):
        summary_by_dir[r["dir_path"]] = dict(r)

    # Collect special tag keys per dir_path in one fast pass
    special_keys = (
        "musicbrainz_releasegroupid", "musicbrainz_discid", "musicbrainz",
        "discogs", "allmusic", "www", "url", "upc", "barcode",
        "isrc", "cddb", "itunes_cddb_1", "qbz:tid", "asin",
    )
    placeholders = ",".join("?" for _ in special_keys)
    special_by_dir: dict[str, dict[str, list[str]]] = defaultdict(lambda: defaultdict(list))
    for r in cur.execute(
        f"""
        SELECT f.dir_path, t.normalized_key, t.value_text
        FROM file_tags t
        JOIN files f ON f.id = t.file_id
        WHERE f.is_audio = 1 AND t.normalized_key IN ({placeholders}) AND t.value_text IS NOT NULL AND t.value_text != ''
        ORDER BY f.rel_path, t.is_foreign, t.tag_order
        """,
        special_keys,
    ):
        vals = special_by_dir[r["dir_path"]][r["normalized_key"]]
        v = r["value_text"].strip()
        if v not in vals and len(vals) < 6:
            vals.append(v)

    # First pass to build release_group_key and sum group track counts
    raw_albums: list[dict[str, Any]] = []
    group_counts: dict[str, int] = defaultdict(int)

    for dr in dir_rows:
        dp = dr["dir_path"]
        top = dr["top_dir"]
        s = summary_by_dir.get(dp, {})
        sp = special_by_dir.get(dp, {})

        is_podcast = 1 if ("Sticky Notes Podcast" in dp or "Podcast" in (s.get("local_album") or "")) else 0

        # Extract MB album ID from either tag or URL
        mb_aid = s.get("mb_albumid")
        if not mb_aid:
            for u in sp.get("musicbrainz", []):
                m = re.search(r"/release/([0-9a-f-]{36})", u, re.I)
                if m:
                    mb_aid = m.group(1).lower()
                    break

        mb_rgid = (sp.get("musicbrainz_releasegroupid") or [None])[0]
        mb_discid = (sp.get("musicbrainz_discid") or [None])[0]

        dc_id = s.get("dc_id")
        dc_url = None
        for key in ("discogs", "www", "url"):
            for u in sp.get(key, []):
                if "discogs.com/" in u.lower():
                    dc_url = u
                    if not dc_id:
                        m = re.search(r"discogs\.com/release/(\d+)", u, re.I)
                        if m:
                            dc_id = m.group(1)
                    break
            if dc_url:
                break
        if dc_id and not dc_url:
            dc_url = f"https://www.discogs.com/release/{dc_id}"

        allmusic_url = (sp.get("allmusic") or [None])[0]
        barcode = s.get("local_barcode") or (sp.get("upc") or [None])[0]
        cddb_id = (sp.get("cddb") or [None])[0]
        cddb_toc = (sp.get("itunes_cddb_1") or [None])[0]
        qbz_tid = (sp.get("qbz:tid") or [None])[0]
        asin = (sp.get("asin") or [None])[0]

        # Pick up to 3 evenly spaced ISRCs for verification
        isrcs = sp.get("isrc", [])
        sample_isrcs = isrcs[:3]

        # Extract 7-digit Universal/DG/Decca catalog number prefix from top_dir if present
        folder_catno = None
        m_cat = FOLDER_CATNO_RE.match(top)
        if m_cat:
            folder_catno = m_cat.group(1)

        # Logical release group key (combines sibling CD1/CD2/DISK1 folders or identical MB release IDs)
        parts = dp.split("/")
        if is_podcast:
            rg_key = f"podcast:{dp}"
        elif mb_aid:
            rg_key = f"mb:{mb_aid}"
        elif len(parts) >= 2 and DISC_LEAF_RE.match(parts[-1]):
            rg_key = f"parent:{'/'.join(parts[:-1])}"
        else:
            # Also group "Album [Disc 1]" / "Album CD1" siblings under same top_dir if same base title
            base_dp = DISC_SUFFIX_RE.sub("", dp).strip()
            if base_dp != dp:
                rg_key = f"discset:{base_dp}"
            else:
                rg_key = f"dir:{dp}"

        group_counts[rg_key] += dr["track_count"]

        # Clean search artist & album
        path_artist, path_album = parse_query_from_path(dp)
        q_album = clean_album_for_search(s.get("local_album")) or path_album
        q_artist = (
            clean_artist_for_search(s.get("local_albumartist"))
            or clean_artist_for_search(s.get("local_artist"))
            or path_artist
        )
        # Fix Qobuz/DG folders where albumartist is composer or empty
        if not q_artist and s.get("local_composer"):
            q_artist = clean_artist_for_search(s.get("local_composer"))

        combined_text = f"{q_artist} {q_album} {dp}"
        is_jp = 1 if JP_KANA_RE.search(combined_text) else 0
        is_cjk = 1 if (CJK_RE.search(combined_text) and not is_jp) else 0

        raw_albums.append({
            "dir_path": dp,
            "top_dir": top,
            "release_group_key": rg_key,
            "is_podcast": is_podcast,
            "track_count": dr["track_count"],
            "total_duration_sec": dr["total_duration_sec"],
            "formats": dr["formats"],
            "tag_origin": dr["tag_origin"],
            "local_album": s.get("local_album"),
            "local_albumartist": s.get("local_albumartist"),
            "local_artist": s.get("local_artist"),
            "local_composer": s.get("local_composer"),
            "local_date": s.get("local_date"),
            "local_genre": s.get("local_genre"),
            "local_label": s.get("local_label"),
            "local_catno": s.get("local_catno"),
            "local_barcode": barcode,
            "folder_catno": folder_catno,
            "sample_isrcs": sample_isrcs,
            "sample_isrcs_json": json.dumps(sample_isrcs),
            "embedded_mb_albumid": mb_aid,
            "embedded_mb_rgid": mb_rgid,
            "embedded_mb_discid": mb_discid,
            "embedded_discogs_id": dc_id,
            "embedded_discogs_url": dc_url,
            "embedded_allmusic_url": allmusic_url,
            "embedded_cddb_id": cddb_id,
            "embedded_cddb_toc": cddb_toc,
            "embedded_qbz_tid": qbz_tid,
            "embedded_asin": asin,
            "query_artist": q_artist,
            "query_album": q_album,
            "is_cjk": is_cjk,
            "is_japanese": is_jp,
        })

    for a in raw_albums:
        a["group_track_count"] = group_counts[a["release_group_key"]]
        cur.execute(
            """
            INSERT INTO albums (
                dir_path, top_dir, release_group_key, is_podcast, track_count, group_track_count,
                total_duration_sec, formats, tag_origin,
                local_album, local_albumartist, local_artist, local_composer, local_date,
                local_genre, local_label, local_catno, local_barcode, folder_catno,
                sample_isrcs_json, embedded_mb_albumid, embedded_mb_rgid, embedded_mb_discid,
                embedded_discogs_id, embedded_discogs_url, embedded_allmusic_url,
                embedded_cddb_id, embedded_cddb_toc, embedded_qbz_tid, embedded_asin,
                query_artist, query_album, is_cjk, is_japanese
            ) VALUES (
                :dir_path, :top_dir, :release_group_key, :is_podcast, :track_count, :group_track_count,
                :total_duration_sec, :formats, :tag_origin,
                :local_album, :local_albumartist, :local_artist, :local_composer, :local_date,
                :local_genre, :local_label, :local_catno, :local_barcode, :folder_catno,
                :sample_isrcs_json, :embedded_mb_albumid, :embedded_mb_rgid, :embedded_mb_discid,
                :embedded_discogs_id, :embedded_discogs_url, :embedded_allmusic_url,
                :embedded_cddb_id, :embedded_cddb_toc, :embedded_qbz_tid, :embedded_asin,
                :query_artist, :query_album, :is_cjk, :is_japanese
            )
            """,
            a,
        )
        a["id"] = cur.lastrowid

    conn.commit()
    return raw_albums


# ---------- Provider 1: Deezer Reconciler ----------

def reconcile_deezer_group(http: CachedRateLimitedHTTP, rep: dict[str, Any]) -> dict[str, Any] | None:
    """Reconcile a logical album group against Deezer Public API (ISRC first, then search)."""
    local_album = rep["local_album"] or rep["query_album"]
    local_artist = rep["local_albumartist"] or rep["local_artist"] or rep["query_artist"]
    local_year = parse_year(rep["local_date"])
    target_tracks = rep["group_track_count"]

    best_album_id: int | None = None
    best_score = 0.0
    best_method = ""

    # 1. Try ISRCs first (super accurate & discovers UPC/barcodes!)
    candidate_ids: dict[int, int] = defaultdict(int)
    for isrc in rep["sample_isrcs"][:2]:
        clean_isrc = re.sub(r"[^A-Za-z0-9]", "", isrc).upper()
        if len(clean_isrc) < 10:
            continue
        st, data = http.get_json(f"https://api.deezer.com/track/isrc:{urllib.parse.quote(clean_isrc)}")
        if st == 200 and isinstance(data, dict) and data.get("id") and not data.get("error"):
            alb = data.get("album") or {}
            if alb.get("id"):
                candidate_ids[int(alb["id"])] += 1

    for aid, hit_cnt in sorted(candidate_ids.items(), key=lambda x: -x[1])[:2]:
        st, alb_data = http.get_json(f"https://api.deezer.com/album/{aid}")
        if st == 200 and isinstance(alb_data, dict) and alb_data.get("id") and not alb_data.get("error"):
            sc = score_candidate(
                local_album,
                local_artist,
                target_tracks,
                local_year,
                alb_data.get("title"),
                (alb_data.get("artist") or {}).get("name"),
                alb_data.get("nb_tracks"),
                parse_year(alb_data.get("release_date")),
            )
            # Only apply strong ISRC boost if album title or track count actually aligns (prevents classical compilation playlists!)
            alb_sim = text_similarity(clean_album_for_search(local_album), clean_album_for_search(alb_data.get("title")))
            tr_close = bool(alb_data.get("nb_tracks") and abs(alb_data["nb_tracks"] - target_tracks) <= max(3, int(target_tracks * 0.2)))
            if norm_barcode(rep["local_barcode"]) and norm_barcode(rep["local_barcode"]) == norm_barcode(alb_data.get("upc")):
                sc = 1.0
                method = "isrc+upc_exact"
            elif alb_sim >= 0.45 or tr_close:
                isrc_boost = 0.20 if hit_cnt >= 2 else 0.14
                sc = min(0.98, round(sc + isrc_boost, 4))
                method = "isrc_multi" if hit_cnt >= 2 else "isrc"
            else:
                # Compilation/playlist hit on Deezer — keep score low so album search can find the real release
                sc = min(sc, 0.50)
                method = "isrc_compilation"
            if sc > best_score:
                best_score = sc
                best_album_id = aid
                best_method = method
                best_alb_obj = alb_data

    # 2. Fallback: Album search if ISRC didn't give a high-confidence match
    if best_score < 0.78:
        q_parts = [p for p in (rep["query_artist"], rep["query_album"]) if p]
        query = " ".join(q_parts)[:120].strip()
        if query:
            url = f"https://api.deezer.com/search/album?q={urllib.parse.quote(query)}&limit=8"
            st, data = http.get_json(url)
            if st == 200 and isinstance(data, dict) and data.get("data"):
                scored_cands = []
                for item in data["data"]:
                    sc = score_candidate(
                        local_album,
                        local_artist,
                        target_tracks,
                        local_year,
                        item.get("title"),
                        (item.get("artist") or {}).get("name"),
                        item.get("nb_tracks"),
                        None,
                    )
                    scored_cands.append((sc, item))
                scored_cands.sort(key=lambda x: -x[0])
                if scored_cands and scored_cands[0][0] >= 0.52 and scored_cands[0][0] > best_score:
                    cand = scored_cands[0][1]
                    aid = int(cand["id"])
                    st2, alb_data = http.get_json(f"https://api.deezer.com/album/{aid}")
                    if st2 == 200 and isinstance(alb_data, dict) and alb_data.get("id") and not alb_data.get("error"):
                        sc2 = score_candidate(
                            local_album,
                            local_artist,
                            target_tracks,
                            local_year,
                            alb_data.get("title"),
                            (alb_data.get("artist") or {}).get("name"),
                            alb_data.get("nb_tracks"),
                            parse_year(alb_data.get("release_date")),
                        )
                        if norm_barcode(rep["local_barcode"]) and norm_barcode(rep["local_barcode"]) == norm_barcode(alb_data.get("upc")):
                            sc2 = 1.0
                            method = "search+upc_exact"
                        else:
                            method = "path_search" if rep["tag_origin"] == "untagged" else "album_artist_search"
                        if sc2 >= 0.55 and sc2 > best_score:
                            best_score = sc2
                            best_album_id = aid
                            best_method = method
                            best_alb_obj = alb_data

    if best_album_id is None or best_score < 0.55:
        return None

    alb = best_alb_obj
    genres = [g.get("name") for g in (alb.get("genres") or {}).get("data", []) if g.get("name")]
    tracks = []
    for idx, tr in enumerate((alb.get("tracks") or {}).get("data", []), start=1):
        tracks.append({
            "disc": tr.get("disk_number") or 1,
            "track": tr.get("track_position") or idx,
            "title": tr.get("title"),
            "duration_sec": tr.get("duration"),
            "recording_id": str(tr.get("id")) if tr.get("id") else None,
            "isrc": tr.get("isrc"),
            "artist": (tr.get("artist") or {}).get("name"),
        })

    exact = best_method.endswith("exact")
    return {
        "source": "deezer",
        "match_method": best_method,
        "confidence_score": best_score,
        "confidence_tier": confidence_tier(best_score, exact=exact),
        "remote_id": str(alb["id"]),
        "remote_secondary_id": None,
        "remote_url": alb.get("link") or f"https://www.deezer.com/album/{alb['id']}",
        "remote_title": alb.get("title"),
        "remote_artist": (alb.get("artist") or {}).get("name"),
        "remote_date": alb.get("release_date"),
        "remote_country": None,
        "remote_label": alb.get("label"),
        "remote_catno": None,
        "remote_barcode": alb.get("upc"),
        "remote_genre": "; ".join(genres) if genres else None,
        "remote_track_count": alb.get("nb_tracks"),
        "remote_disc_count": None,
        "remote_format": "Digital Media",
        "remote_status": "Official",
        "tracks": tracks,
        "urls": [{"site": "deezer", "rel_type": "streaming", "url": alb.get("link") or f"https://www.deezer.com/album/{alb['id']}"}],
    }


# ---------- Provider 2: MusicBrainz API v2 Reconciler ----------

def _mb_artist_credit(ac_list: list[dict[str, Any]] | None) -> str | None:
    if not ac_list:
        return None
    out = []
    for item in ac_list:
        out.append(item.get("name") or (item.get("artist") or {}).get("name") or "")
        out.append(item.get("joinphrase") or "")
    s = "".join(out).strip()
    return s or None


def _mb_parse_release(rel: dict[str, Any], method: str, score: float, exact: bool) -> dict[str, Any]:
    labels = []
    catnos = []
    for li in rel.get("label-info", []):
        lbl = (li.get("label") or {}).get("name")
        cat = li.get("catalog-number")
        if lbl and lbl not in labels:
            labels.append(lbl)
        if cat and cat not in catnos:
            catnos.append(cat)

    media = rel.get("media", [])
    formats = list(dict.fromkeys(m.get("format") for m in media if m.get("format")))
    tracks = []
    total_tracks = 0
    for m in media:
        disc_pos = m.get("position") or 1
        m_tracks = m.get("tracks") or []
        total_tracks += m.get("track-count") or len(m_tracks)
        for tr in m_tracks:
            rec = tr.get("recording") or {}
            length_ms = tr.get("length") or rec.get("length")
            tracks.append({
                "disc": disc_pos,
                "track": tr.get("position"),
                "number": tr.get("number"),
                "title": tr.get("title") or rec.get("title"),
                "duration_sec": round(length_ms / 1000.0, 3) if length_ms else None,
                "recording_id": rec.get("id"),
                "isrc": (rec.get("isrcs") or [None])[0] if isinstance(rec.get("isrcs"), list) else None,
                "artist": _mb_artist_credit(tr.get("artist-credit") or rec.get("artist-credit")),
            })

    urls = [{"site": "musicbrainz", "rel_type": "release", "url": f"https://musicbrainz.org/release/{rel['id']}"}]
    for r in rel.get("relations", []):
        u = (r.get("url") or {}).get("resource")
        if u:
            site, _ = classify_url_site(u)
            urls.append({"site": site, "rel_type": r.get("type") or "url", "url": u})
    if rel.get("asin"):
        urls.append({"site": "amazon", "rel_type": "amazon asin", "url": f"https://www.amazon.com/dp/{rel['asin']}"})

    rg = rel.get("release-group") or {}
    return {
        "source": "musicbrainz",
        "match_method": method,
        "confidence_score": score,
        "confidence_tier": confidence_tier(score, exact=exact),
        "remote_id": rel["id"],
        "remote_secondary_id": rg.get("id"),
        "remote_url": f"https://musicbrainz.org/release/{rel['id']}",
        "remote_title": rel.get("title"),
        "remote_artist": _mb_artist_credit(rel.get("artist-credit")),
        "remote_date": rel.get("date") or rg.get("first-release-date"),
        "remote_country": rel.get("country"),
        "remote_label": "; ".join(labels) if labels else None,
        "remote_catno": "; ".join(catnos) if catnos else None,
        "remote_barcode": rel.get("barcode"),
        "remote_genre": rg.get("primary-type"),
        "remote_track_count": total_tracks or None,
        "remote_disc_count": len(media) or None,
        "remote_format": "; ".join(formats) if formats else None,
        "remote_status": rel.get("status"),
        "tracks": tracks,
        "urls": urls,
    }


def _mb_fetch_full_release(http: CachedRateLimitedHTTP, mbid: str) -> dict[str, Any] | None:
    url = f"https://musicbrainz.org/ws/2/release/{mbid}?fmt=json&inc=artists+labels+release-groups+recordings+url-rels"
    st, data = http.get_json(url)
    if st == 200 and isinstance(data, dict) and data.get("id"):
        return data
    return None


def _mb_pick_best_candidate(
    releases: list[dict[str, Any]],
    local_album: str | None,
    local_artist: str | None,
    target_tracks: int,
    local_year: int | None,
    local_bc: str,
) -> tuple[float, dict[str, Any] | None]:
    best_sc = 0.0
    best_rel = None
    for rel in releases:
        t_cnt = rel.get("track-count")
        if t_cnt is None:
            t_cnt = sum(m.get("track-count", 0) for m in rel.get("media", []))
        sc = score_candidate(
            local_album,
            local_artist,
            target_tracks,
            local_year,
            rel.get("title"),
            _mb_artist_credit(rel.get("artist-credit")),
            t_cnt or None,
            parse_year(rel.get("date")),
        )
        # Prefer Official releases & exact barcode matches
        if local_bc and norm_barcode(rel.get("barcode")) == local_bc:
            sc = max(sc, 0.96)
        if rel.get("status") == "Official":
            sc = min(1.0, sc + 0.02)
        if sc > best_sc:
            best_sc = sc
            best_rel = rel
    return round(best_sc, 4), best_rel


def reconcile_musicbrainz_group(
    http: CachedRateLimitedHTTP,
    rep: dict[str, Any],
    deezer_upc: str | None = None,
) -> dict[str, Any] | None:
    """Waterfall reconciliation against MusicBrainz API v2."""
    local_album = rep["local_album"] or rep["query_album"]
    local_artist = rep["local_albumartist"] or rep["local_artist"] or rep["query_artist"]
    local_year = parse_year(rep["local_date"])
    target_tracks = rep["group_track_count"]
    local_bc = norm_barcode(rep["local_barcode"] or deezer_upc)

    # 1. Existing MusicBrainz Release ID in tags
    if rep["embedded_mb_albumid"]:
        rel = _mb_fetch_full_release(http, rep["embedded_mb_albumid"])
        if rel:
            return _mb_parse_release(rel, "existing_mbid", 1.0, exact=True)

    # 2. Existing MusicBrainz DiscID
    if rep["embedded_mb_discid"]:
        st, data = http.get_json(
            f"https://musicbrainz.org/ws/2/discid/{urllib.parse.quote(rep['embedded_mb_discid'])}?fmt=json&inc=artists+labels"
        )
        if st == 200 and isinstance(data, dict) and data.get("releases"):
            _, cand = _mb_pick_best_candidate(data["releases"], local_album, local_artist, target_tracks, local_year, local_bc)
            if cand:
                full = _mb_fetch_full_release(http, cand["id"])
                if full:
                    return _mb_parse_release(full, "existing_discid", 0.99, exact=True)

    # 3. Barcode / UPC lookup (from local tag OR discovered via Deezer!)
    for raw_bc, src_tag in ((rep["local_barcode"], "barcode"), (deezer_upc, "deezer_upc->mb_barcode")):
        bc_digits = re.sub(r"\D+", "", raw_bc or "")
        if len(bc_digits) >= 10:
            # Try exact digits and 12/13-digit variants in one Lucene OR query
            variants = {bc_digits}
            if len(bc_digits) == 14 and bc_digits.startswith("0"):
                variants.add(bc_digits[1:])
                variants.add(bc_digits[2:])
            elif len(bc_digits) == 13 and bc_digits.startswith("0"):
                variants.add(bc_digits[1:])
            elif len(bc_digits) == 12:
                variants.add("0" + bc_digits)
            q = " OR ".join(f"barcode:{v}" for v in sorted(variants))
            st, data = http.get_json(f"https://musicbrainz.org/ws/2/release/?query={urllib.parse.quote(q)}&fmt=json&limit=8")
            if st == 200 and isinstance(data, dict) and data.get("releases"):
                sc, cand = _mb_pick_best_candidate(data["releases"], local_album, local_artist, target_tracks, local_year, norm_barcode(bc_digits))
                if cand:
                    full = _mb_fetch_full_release(http, cand["id"])
                    if full:
                        return _mb_parse_release(full, src_tag, max(sc, 0.95), exact=True)

    # 4. Catalog Number lookup BEFORE ISRC (fast, exact on DG/Decca/Universal & tagged releases!)
    catno_to_try = rep["local_catno"] or rep["folder_catno"]
    if catno_to_try:
        cleaned_cat = catno_to_try.strip()
        queries = [f'catno:"{cleaned_cat}"']
        digits_only = re.sub(r"\D+", "", cleaned_cat)
        if len(digits_only) == 7:
            queries.append(f'catno:"{digits_only[:3]} {digits_only[3:]}"')
            queries.append(f'catno:"{digits_only[:3]} {digits_only[3:6]}-{digits_only[6]}"')
            queries.append(f'catno:"00289 {digits_only[:3]} {digits_only[3:]}"')
        q = " OR ".join(dict.fromkeys(queries))
        st, data = http.get_json(f"https://musicbrainz.org/ws/2/release/?query={urllib.parse.quote(q)}&fmt=json&limit=8")
        if st == 200 and isinstance(data, dict) and data.get("releases"):
            sc, cand = _mb_pick_best_candidate(data["releases"], local_album, local_artist, target_tracks, local_year, local_bc)
            if cand and sc >= 0.35:
                full = _mb_fetch_full_release(http, cand["id"])
                if full:
                    # Verify catalog number digits actually match returned label-info (handles German/French localized titles!)
                    ret_cats = [re.sub(r"\D+", "", li.get("catalog-number") or "") for li in full.get("label-info", [])]
                    cat_exact = bool(len(digits_only) >= 6 and any(digits_only in rc for rc in ret_cats))
                    final_sc = max(sc, 0.92) if cat_exact else min(0.95, round(sc + 0.12, 4))
                    method = "catno" if rep["local_catno"] else "folder_catno"
                    return _mb_parse_release(full, method, final_sc, exact=cat_exact)

    # 5. ISRC lookup (single ISRC call; fast and avoids double calls!)
    if rep["sample_isrcs"]:
        rel_votes: dict[str, int] = defaultdict(int)
        rel_objs: dict[str, dict[str, Any]] = {}
        clean_isrc = re.sub(r"[^A-Za-z0-9]", "", rep["sample_isrcs"][0]).upper()
        if len(clean_isrc) >= 10:
            st, data = http.get_json(f"https://musicbrainz.org/ws/2/isrc/{urllib.parse.quote(clean_isrc)}?fmt=json&inc=releases+artists")
            if st == 200 and isinstance(data, dict):
                for rec in data.get("recordings", []):
                    for r in rec.get("releases", []):
                        rel_votes[r["id"]] += 1
                        rel_objs[r["id"]] = r
        if rel_objs:
            best_sc = 0.0
            best_rid = None
            for rid, r in rel_objs.items():
                sc, _ = _mb_pick_best_candidate([r], local_album, local_artist, target_tracks, local_year, local_bc)
                tot = min(0.98, round(sc + 0.14, 4))
                if tot > best_sc:
                    best_sc = tot
                    best_rid = rid
            if best_rid and best_sc >= 0.62:
                full = _mb_fetch_full_release(http, best_rid)
                if full:
                    return _mb_parse_release(full, "isrc", best_sc, exact=(best_sc >= 0.92))

    # 6. Combined single-request Album + Artist Lucene search (exact phrase OR soft tokens in ONE call!)
    q_alb = (rep["query_album"] or "").replace('"', " ").strip()
    q_art = (rep["query_artist"] or "").replace('"', " ").strip()
    clauses = []
    if q_alb and q_art:
        clauses.append(f'(release:"{q_alb[:85]}" AND artist:"{q_art[:55]}")')
        short_alb = " ".join(norm_text(q_alb).split()[:6])
        short_art = " ".join(norm_text(q_art).split()[:4])
        if short_alb and short_art:
            clauses.append(f"(release:({short_alb}) AND artist:({short_art}))")
    elif q_alb:
        clauses.append(f'release:"{q_alb[:85]}"')

    if clauses:
        sq = " OR ".join(dict.fromkeys(clauses))
        st, data = http.get_json(f"https://musicbrainz.org/ws/2/release/?query={urllib.parse.quote(sq)}&fmt=json&limit=8")
        if st == 200 and isinstance(data, dict) and data.get("releases"):
            sc, cand = _mb_pick_best_candidate(data["releases"], local_album, local_artist, target_tracks, local_year, local_bc)
            if cand and sc >= 0.56:
                full = _mb_fetch_full_release(http, cand["id"])
                if full:
                    method = "path_search" if rep["tag_origin"] == "untagged" else "album_artist_search"
                    return _mb_parse_release(full, method, sc, exact=False)

    return None


# ---------- Provider 3: Apple iTunes Search / Lookup Reconciler ----------

def reconcile_itunes_group(
    http: CachedRateLimitedHTTP,
    rep: dict[str, Any],
    apple_id_hint: str | None = None,
) -> dict[str, Any] | None:
    """Reconcile a logical album group against Apple iTunes Search / Lookup API."""
    local_album = rep["local_album"] or rep["query_album"]
    local_artist = rep["local_albumartist"] or rep["local_artist"] or rep["query_artist"]
    local_year = parse_year(rep["local_date"])
    target_tracks = rep["group_track_count"]
    country = "tw" if rep["is_cjk"] else ("jp" if rep["is_japanese"] else "us")

    # 1. Direct lookup if MusicBrainz gave us an Apple Music album ID!
    if apple_id_hint and apple_id_hint.isdigit():
        st, data = http.get_json(f"https://itunes.apple.com/lookup?id={apple_id_hint}&entity=song&country={country}")
        if (st != 200 or not data or data.get("resultCount", 0) == 0) and country != "us":
            st, data = http.get_json(f"https://itunes.apple.com/lookup?id={apple_id_hint}&entity=song&country=us")
        if st == 200 and isinstance(data, dict) and data.get("results"):
            coll = next((x for x in data["results"] if x.get("wrapperType") == "collection"), None)
            if coll:
                return _parse_itunes_result(coll, data["results"], "mb_url_rel_id", 0.96, exact=True)

    # 2. Search album with regional storefront
    term = " ".join(p for p in (rep["query_artist"], rep["query_album"]) if p)[:100].strip()
    if not term:
        return None

    best_sc = 0.0
    best_coll = None
    storefronts = [country] + (["us"] if country != "us" else [])
    for sf in storefronts:
        url = f"https://itunes.apple.com/search?term={urllib.parse.quote(term)}&entity=album&limit=8&country={sf}"
        st, data = http.get_json(url)
        if st == 200 and isinstance(data, dict) and data.get("results"):
            for item in data["results"]:
                if item.get("wrapperType") != "collection":
                    continue
                sc = score_candidate(
                    local_album,
                    local_artist,
                    target_tracks,
                    local_year,
                    item.get("collectionName"),
                    item.get("artistName"),
                    item.get("trackCount"),
                    parse_year(item.get("releaseDate")),
                )
                if sc > best_sc:
                    best_sc = sc
                    best_coll = item
            if best_sc >= 0.78:
                break

    if best_coll and best_sc >= 0.56:
        method = "path_search" if rep["tag_origin"] == "untagged" else f"itunes_search_{country}"
        return _parse_itunes_result(best_coll, [best_coll], method, best_sc, exact=False)
    return None


def _parse_itunes_result(
    coll: dict[str, Any],
    results: list[dict[str, Any]],
    method: str,
    score: float,
    exact: bool,
) -> dict[str, Any]:
    tracks = []
    for x in results:
        if x.get("wrapperType") == "track":
            ms = x.get("trackTimeMillis")
            tracks.append({
                "disc": x.get("discNumber") or 1,
                "track": x.get("trackNumber"),
                "title": x.get("trackName"),
                "duration_sec": round(ms / 1000.0, 3) if ms else None,
                "recording_id": str(x.get("trackId")) if x.get("trackId") else None,
                "isrc": None,
                "artist": x.get("artistName"),
            })
    rel_date = (coll.get("releaseDate") or "")[:10] or None
    cid = str(coll.get("collectionId")) if coll.get("collectionId") else None
    curl = coll.get("collectionViewUrl") or (f"https://music.apple.com/album/{cid}" if cid else None)
    return {
        "source": "itunes",
        "match_method": method,
        "confidence_score": score,
        "confidence_tier": confidence_tier(score, exact=exact),
        "remote_id": cid,
        "remote_secondary_id": str(coll.get("amgArtistId")) if coll.get("amgArtistId") else None,
        "remote_url": curl,
        "remote_title": coll.get("collectionName"),
        "remote_artist": coll.get("artistName"),
        "remote_date": rel_date,
        "remote_country": coll.get("country"),
        "remote_label": coll.get("copyright"),
        "remote_catno": None,
        "remote_barcode": None,
        "remote_genre": coll.get("primaryGenreName"),
        "remote_track_count": coll.get("trackCount"),
        "remote_disc_count": None,
        "remote_format": "Digital Media",
        "remote_status": "Official",
        "tracks": tracks,
        "urls": ([{"site": "apple_music", "rel_type": "streaming", "url": curl}] if curl else []),
    }


# ---------- Optional Provider 4: Discogs API (if DISCOGS_TOKEN is provided) ----------

def reconcile_discogs_group(
    http: CachedRateLimitedHTTP,
    rep: dict[str, Any],
    token: str,
    discogs_id_hint: str | None = None,
    deezer_upc: str | None = None,
) -> dict[str, Any] | None:
    headers = {"Authorization": f"Discogs token={token}"}
    local_album = rep["local_album"] or rep["query_album"]
    local_artist = rep["local_albumartist"] or rep["local_artist"] or rep["query_artist"]
    local_year = parse_year(rep["local_date"])
    target_tracks = rep["group_track_count"]

    # 1. Direct release ID (from embedded tag or MusicBrainz url-rel)
    rel_id = rep["embedded_discogs_id"] or discogs_id_hint
    if rel_id and str(rel_id).isdigit():
        st, data = http.get_json(f"https://api.discogs.com/releases/{rel_id}", headers=headers)
        if st == 200 and isinstance(data, dict) and data.get("id"):
            return _parse_discogs_release(data, "existing_discogs_id", 0.99, exact=True)

    # 2. Direct master URL (from embedded tag like https://www.discogs.com/master/68365)
    if rep["embedded_discogs_url"]:
        m_master = re.search(r"discogs\.com/master/(\d+)", rep["embedded_discogs_url"], re.I)
        if m_master:
            st, mdata = http.get_json(f"https://api.discogs.com/masters/{m_master.group(1)}", headers=headers)
            if st == 200 and isinstance(mdata, dict) and mdata.get("main_release"):
                st2, rdata = http.get_json(f"https://api.discogs.com/releases/{mdata['main_release']}", headers=headers)
                if st2 == 200 and isinstance(rdata, dict) and rdata.get("id"):
                    return _parse_discogs_release(rdata, "existing_discogs_master", 0.96, exact=True)

    # 3. Search waterfall: barcode (local or Deezer UPC) -> catno (local or DG folder prefix) -> artist+title
    search_attempts: list[tuple[str, dict[str, Any], bool]] = []
    for raw_bc, m_name in ((rep["local_barcode"], "discogs_barcode"), (deezer_upc, "deezer_upc->discogs_barcode")):
        bc = re.sub(r"\D+", "", raw_bc or "")
        if len(bc) >= 10:
            search_attempts.append((m_name, {"barcode": bc, "type": "release", "per_page": 8}, True))
    catno_try = rep["local_catno"] or rep["folder_catno"]
    catno_digits = re.sub(r"\D+", "", catno_try or "")
    if catno_try:
        m_name = "discogs_catno" if rep["local_catno"] else "discogs_folder_catno"
        # Format 7-digit DG/Philips/Decca catalog numbers as "447 427-2" too!
        if len(catno_digits) == 7 and not rep["local_catno"]:
            search_attempts.append((m_name, {"catno": f"{catno_digits[:3]} {catno_digits[3:6]}-{catno_digits[6]}", "type": "release", "per_page": 8}, False))
        search_attempts.append((m_name, {"catno": catno_try.strip(), "type": "release", "per_page": 8}, False))
    if rep["query_album"]:
        q_params: dict[str, Any] = {"release_title": rep["query_album"][:80], "type": "release", "per_page": 8}
        if rep["query_artist"]:
            q_params["artist"] = rep["query_artist"][:60]
        m_name = "path_search" if rep["tag_origin"] == "untagged" else "discogs_search"
        search_attempts.append((m_name, q_params, False))

    best_cand_id = None
    best_pre_score = 0.0
    best_method = ""
    best_exact = False

    for method, params, is_bc in search_attempts:
        url = "https://api.discogs.com/database/search?" + urllib.parse.urlencode(params)
        st, data = http.get_json(url, headers=headers)
        if st != 200 or not isinstance(data, dict) or not data.get("results"):
            continue
        for item in data["results"]:
            if not item.get("id"):
                continue
            # Discogs search titles are usually "Artist - Album"
            full_t = item.get("title") or ""
            if " - " in full_t:
                r_art, r_alb = full_t.split(" - ", 1)
            else:
                r_art, r_alb = "", full_t
            sc = score_candidate(
                local_album,
                local_artist,
                target_tracks,
                local_year,
                r_alb,
                r_art,
                None,
                parse_year(str(item.get("year") or "")),
            )
            if is_bc:
                sc = max(sc, 0.94)
            elif method in ("discogs_catno", "discogs_folder_catno"):
                sc = min(0.95, round(sc + 0.14, 4))
            if sc > best_pre_score:
                best_pre_score = sc
                best_cand_id = item["id"]
                best_method = method
                best_exact = is_bc
        if best_pre_score >= 0.80:
            break

    if best_cand_id and best_pre_score >= 0.56:
        st2, full = http.get_json(f"https://api.discogs.com/releases/{best_cand_id}", headers=headers)
        if st2 == 200 and isinstance(full, dict) and full.get("id"):
            r_tracks = [t for t in full.get("tracklist", []) if t.get("type_") == "track"]
            r_artist = ", ".join(a.get("name", "") for a in full.get("artists", []))
            sc_full = score_candidate(
                local_album,
                local_artist,
                target_tracks,
                local_year,
                full.get("title"),
                r_artist,
                len(r_tracks) or None,
                full.get("year"),
            )
            if best_exact:
                sc_full = max(sc_full, 0.95)
            elif best_method in ("discogs_catno", "discogs_folder_catno"):
                ret_cats = [re.sub(r"\D+", "", l.get("catno") or "") for l in full.get("labels", [])]
                cat_exact = bool(len(catno_digits) >= 6 and any(catno_digits in rc for rc in ret_cats))
                sc_full = max(sc_full, 0.91) if cat_exact else min(0.95, round(sc_full + 0.12, 4))
                best_exact = best_exact or cat_exact
            if sc_full >= 0.56 or best_exact:
                return _parse_discogs_release(full, best_method, sc_full, exact=best_exact)
    return None


def _parse_discogs_duration(dur: str | None) -> float | None:
    if not dur or ":" not in dur:
        return None
    parts = dur.strip().split(":")
    try:
        if len(parts) == 2:
            return float(int(parts[0]) * 60 + int(parts[1]))
        if len(parts) == 3:
            return float(int(parts[0]) * 3600 + int(parts[1]) * 60 + int(parts[2]))
    except ValueError:
        return None
    return None


def _parse_discogs_release(rel: dict[str, Any], method: str, score: float, exact: bool) -> dict[str, Any]:
    labels = list(dict.fromkeys(l.get("name") for l in rel.get("labels", []) if l.get("name")))
    catnos = list(dict.fromkeys(l.get("catno") for l in rel.get("labels", []) if l.get("catno") and l.get("catno").lower() != "none"))
    barcodes = [i.get("value") for i in rel.get("identifiers", []) if (i.get("type") or "").lower() == "barcode" and i.get("value")]
    formats = list(dict.fromkeys(f.get("name") for f in rel.get("formats", []) if f.get("name")))
    genres_styles = list(dict.fromkeys((rel.get("genres") or []) + (rel.get("styles") or [])))
    tracks = []
    idx = 0
    for t in rel.get("tracklist", []):
        if t.get("type_") != "track":
            continue
        idx += 1
        tracks.append({
            "disc": 1,
            "track": idx,
            "number": t.get("position"),
            "title": t.get("title"),
            "duration_sec": _parse_discogs_duration(t.get("duration")),
            "recording_id": None,
            "isrc": None,
            "artist": ", ".join(a.get("name", "") for a in t.get("artists", [])) or None,
        })
    rurl = rel.get("uri") or f"https://www.discogs.com/release/{rel['id']}"
    urls = [{"site": "discogs", "rel_type": "release", "url": rurl}]
    if rel.get("master_id"):
        urls.append({"site": "discogs", "rel_type": "master", "url": f"https://www.discogs.com/master/{rel['master_id']}"})
    return {
        "source": "discogs",
        "match_method": method,
        "confidence_score": score,
        "confidence_tier": confidence_tier(score, exact=exact),
        "remote_id": str(rel["id"]),
        "remote_secondary_id": str(rel.get("master_id")) if rel.get("master_id") else None,
        "remote_url": rurl,
        "remote_title": rel.get("title"),
        "remote_artist": ", ".join(re.sub(r"\s*\(\d+\)$", "", a.get("name", "")) for a in rel.get("artists", [])),
        "remote_date": rel.get("released") or (str(rel["year"]) if rel.get("year") else None),
        "remote_country": rel.get("country"),
        "remote_label": "; ".join(labels) if labels else None,
        "remote_catno": "; ".join(catnos) if catnos else None,
        "remote_barcode": barcodes[0] if barcodes else None,
        "remote_genre": "; ".join(genres_styles) if genres_styles else None,
        "remote_track_count": len(tracks) or None,
        "remote_disc_count": None,
        "remote_format": "; ".join(formats) if formats else None,
        "remote_status": rel.get("status"),
        "tracks": tracks,
        "urls": urls,
    }


# ---------- Persist matches, cross-site links, track alignment, and diffs ----------

def save_match(conn: sqlite3.Connection, album_id: int, match: dict[str, Any]) -> None:
    conn.execute(
        """
        INSERT OR REPLACE INTO catalog_matches (
            album_id, source, match_method, confidence_score, confidence_tier,
            remote_id, remote_secondary_id, remote_url, remote_title, remote_artist,
            remote_date, remote_country, remote_label, remote_catno, remote_barcode,
            remote_genre, remote_track_count, remote_disc_count, remote_format,
            remote_status, tracks_json, urls_json, matched_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            album_id,
            match["source"],
            match["match_method"],
            match["confidence_score"],
            match["confidence_tier"],
            match["remote_id"],
            match["remote_secondary_id"],
            match["remote_url"],
            match["remote_title"],
            match["remote_artist"],
            match["remote_date"],
            match["remote_country"],
            match["remote_label"],
            match["remote_catno"],
            match["remote_barcode"],
            match["remote_genre"],
            match["remote_track_count"],
            match["remote_disc_count"],
            match["remote_format"],
            match["remote_status"],
            json.dumps(match.get("tracks") or [], ensure_ascii=False),
            json.dumps(match.get("urls") or [], ensure_ascii=False),
            dt.datetime.now(dt.timezone.utc).isoformat(),
        ),
    )


def add_cross_link(
    conn: sqlite3.Connection,
    album_id: int,
    site_slug: str,
    external_id: str | None,
    url: str | None,
    provenance: str,
) -> None:
    if not external_id and not url:
        return
    conn.execute(
        """
        INSERT OR IGNORE INTO cross_site_links (album_id, site_slug, external_id, url, provenance)
        VALUES (?, ?, ?, ?, ?)
        """,
        (album_id, site_slug, external_id, url, provenance),
    )


def compute_diffs_and_track_alignment(conn: sqlite3.Connection, albums: list[dict[str, Any]]) -> None:
    cur = conn.cursor()

    for alb in albums:
        aid = alb["id"]
        # 1. Seed cross_site_links from local embedded tags
        if alb["embedded_mb_albumid"]:
            add_cross_link(conn, aid, "musicbrainz", alb["embedded_mb_albumid"], f"https://musicbrainz.org/release/{alb['embedded_mb_albumid']}", "embedded_tag")
        if alb["embedded_discogs_id"] or alb["embedded_discogs_url"]:
            add_cross_link(conn, aid, "discogs", alb["embedded_discogs_id"], alb["embedded_discogs_url"], "embedded_tag")
        if alb["embedded_allmusic_url"]:
            _, ext_id = classify_url_site(alb["embedded_allmusic_url"])
            add_cross_link(conn, aid, "allmusic", ext_id, alb["embedded_allmusic_url"], "embedded_tag")
        if alb["embedded_qbz_tid"]:
            add_cross_link(conn, aid, "qobuz", alb["embedded_qbz_tid"], None, "embedded_tag")
        if alb["embedded_cddb_id"]:
            add_cross_link(conn, aid, "gracenote", alb["embedded_cddb_id"], None, "embedded_tag_cddb")
        if alb["embedded_asin"]:
            add_cross_link(conn, aid, "amazon", alb["embedded_asin"], f"https://www.amazon.com/dp/{alb['embedded_asin']}", "embedded_tag")

        # 2. Load matches for this album
        matches = [dict(r) for r in cur.execute("SELECT * FROM catalog_matches WHERE album_id = ?", (aid,))]
        by_src = {m["source"]: m for m in matches}

        for m in matches:
            urls = json.loads(m["urls_json"] or "[]")
            prov = f"{m['source']}_url_rel" if m["source"] == "musicbrainz" else f"{m['source']}_api"
            for uo in urls:
                u = uo.get("url")
                if not u:
                    continue
                slug, ext_id = classify_url_site(u)
                if slug == "musicbrainz" and m["source"] == "musicbrainz":
                    add_cross_link(conn, aid, "musicbrainz", m["remote_id"], u, "musicbrainz_api")
                else:
                    add_cross_link(conn, aid, slug, ext_id, u, prov)

        # 3. Determine best reconciliation status & summary columns
        if alb["is_podcast"]:
            status = "podcast"
            best_m = None
        elif not matches:
            status = "unmatched"
            best_m = None
        else:
            # Prefer MusicBrainz/Discogs/AcoustID when exact_id or high confidence, else highest confidence score
            priority = {"musicbrainz": 4, "discogs": 3, "acoustid": 3, "deezer": 2, "itunes": 1, "web_search": 1}
            tier_rank = {"exact_id": 4, "high": 3, "medium": 2, "low": 1, "none": 0}
            best_m = max(
                matches,
                key=lambda m: (
                    tier_rank.get(m["confidence_tier"], 0),
                    priority.get(m["source"], 0) if m["confidence_tier"] in ("exact_id", "high") else 0,
                    round(m["confidence_score"], 2),
                    priority.get(m["source"], 0),
                ),
            )
            tier = best_m["confidence_tier"]
            status = {
                "exact_id": "verified_id",
                "high": "high_confidence",
                "medium": "medium_confidence",
                "low": "low_confidence",
            }.get(tier, "unmatched")

        links = [dict(r) for r in cur.execute("SELECT site_slug, external_id, url FROM cross_site_links WHERE album_id = ?", (aid,))]
        link_by_site: dict[str, str] = {}
        for lk in links:
            if lk["site_slug"] not in link_by_site and (lk["url"] or lk["external_id"]):
                link_by_site[lk["site_slug"]] = lk["url"] or lk["external_id"]

        mb_m = by_src.get("musicbrainz")
        dc_m = by_src.get("discogs")
        ac_m = by_src.get("acoustid")
        dz_m = by_src.get("deezer")
        it_m = by_src.get("itunes")
        ws_m = by_src.get("web_search")

        cur.execute(
            """
            UPDATE albums SET
                reconciled_status = ?,
                best_source = ?,
                best_score = ?,
                matched_sources_json = ?,
                mb_release_id = ?,
                mb_release_group_id = ?,
                discogs_url = ?,
                deezer_album_id = ?,
                itunes_collection_id = ?,
                allmusic_url = ?,
                spotify_url = ?,
                wikidata_url = ?,
                qobuz_url = ?
            WHERE id = ?
            """,
            (
                status,
                best_m["source"] if best_m else None,
                best_m["confidence_score"] if best_m else None,
                json.dumps(sorted(by_src.keys())),
                (mb_m["remote_id"] if mb_m else alb["embedded_mb_albumid"]),
                (mb_m["remote_secondary_id"] if mb_m else alb["embedded_mb_rgid"]),
                link_by_site.get("discogs"),
                dz_m["remote_id"] if dz_m else None,
                it_m["remote_id"] if it_m else None,
                link_by_site.get("allmusic"),
                link_by_site.get("spotify"),
                link_by_site.get("wikidata"),
                link_by_site.get("qobuz"),
                aid,
            ),
        )

        # 4. Field-level reconciliation diffs against best primary match
        diff_source = mb_m or dc_m or ac_m or dz_m or it_m or ws_m
        if diff_source and not alb["is_podcast"]:
            src = diff_source["source"]
            comparisons = [
                ("album", alb["local_album"], diff_source["remote_title"]),
                ("artist", alb["local_albumartist"] or alb["local_artist"], diff_source["remote_artist"]),
                ("date", alb["local_date"], diff_source["remote_date"]),
                ("label", alb["local_label"], diff_source["remote_label"]),
                ("catalognumber", alb["local_catno"], diff_source["remote_catno"]),
                ("barcode", alb["local_barcode"], diff_source["remote_barcode"]),
                ("musicbrainz_albumid", alb["embedded_mb_albumid"], mb_m["remote_id"] if mb_m else None),
                ("discogs_url", alb["embedded_discogs_url"], link_by_site.get("discogs")),
            ]
            for fname, lval, rval in comparisons:
                if not lval and not rval:
                    continue
                if not lval and rval:
                    d_status, note = "missing_local", "Available from reconciled catalog"
                elif lval and not rval:
                    d_status, note = "missing_remote", None
                else:
                    if fname == "barcode":
                        same = norm_barcode(lval) == norm_barcode(rval)
                        d_status = "exact_match" if lval == rval else ("normalized_match" if same else "mismatch")
                        note = None if same else "Barcode/UPC differs"
                    elif fname == "date":
                        ly, ry = parse_year(lval), parse_year(rval)
                        if lval.strip() == rval.strip():
                            d_status, note = "exact_match", None
                        elif ly and ry and ly == ry:
                            d_status, note = "normalized_match", "Same year, different date precision"
                        else:
                            d_status, note = "mismatch", f"Year differs ({ly} vs {ry})"
                    elif fname in ("musicbrainz_albumid", "discogs_url"):
                        same = lval.strip().lower() == rval.strip().lower()
                        d_status = "exact_match" if same else "mismatch"
                        note = None if same else "Different release pressing/edition ID"
                    elif fname == "catalognumber":
                        c_l = re.sub(r"[\s-]+", "", lval).upper()
                        c_r = re.sub(r"[\s-]+", "", rval).upper()
                        same = c_l == c_r or c_l in c_r or c_r in c_l
                        d_status = "exact_match" if lval == rval else ("normalized_match" if same else "mismatch")
                        note = None if same else "Catalog number differs"
                    else:
                        sim = text_similarity(lval, rval)
                        if lval.strip() == rval.strip():
                            d_status, note = "exact_match", None
                        elif sim >= 0.80:
                            d_status, note = "normalized_match", f"sim={sim:.2f}"
                        else:
                            d_status, note = "mismatch", f"sim={sim:.2f}"
                cur.execute(
                    """
                    INSERT INTO reconciliation_diffs (album_id, source, field_name, local_value, remote_value, status, note)
                    VALUES (?, ?, ?, ?, ?, ?, ?)
                    """,
                    (aid, src, fname, lval, rval, d_status, note),
                )

            # Track count comparison (compare group_track_count against remote_track_count)
            r_tc = diff_source["remote_track_count"]
            if r_tc:
                l_tc = alb["group_track_count"]
                tc_status = "exact_match" if l_tc == r_tc else "mismatch"
                tc_note = None if l_tc == r_tc else f"Local group has {l_tc} tracks vs remote {r_tc}"
                cur.execute(
                    """
                    INSERT INTO reconciliation_diffs (album_id, source, field_name, local_value, remote_value, status, note)
                    VALUES (?, ?, 'track_count', ?, ?, ?, ?)
                    """,
                    (aid, src, str(l_tc), str(r_tc), tc_status, tc_note),
                )

        # 5. Track-level alignment for this directory's files
        track_src = None
        for cand_m in (mb_m, dc_m, dz_m, it_m):
            if cand_m and cand_m["tracks_json"] and cand_m["tracks_json"] != "[]":
                track_src = cand_m
                break
        if track_src and not alb["is_podcast"]:
            remote_tracks = json.loads(track_src["tracks_json"])
            local_files = [
                dict(r)
                for r in cur.execute(
                    """
                    SELECT f.id AS file_id, f.filename, f.duration_sec,
                           s.title, s.tracknumber, s.discnumber, s.isrc
                    FROM files f
                    JOIN v_audio_summary s ON s.file_id = f.id
                    WHERE f.is_audio = 1 AND f.dir_path = ?
                    ORDER BY f.filename
                    """,
                    (alb["dir_path"],),
                )
            ]
            by_isrc = {re.sub(r"[^A-Za-z0-9]", "", t["isrc"]).upper(): t for t in remote_tracks if t.get("isrc")}
            used_indices: set[int] = set()

            for idx_local, lf in enumerate(local_files, start=1):
                matched_tr = None
                matched_idx = None
                m_method = ""

                # Parse local track & disc ints
                lt_num = None
                if lf["tracknumber"]:
                    m_tr = re.match(r"(\d+)", str(lf["tracknumber"]))
                    if m_tr:
                        lt_num = int(m_tr.group(1))
                ld_num = None
                if lf["discnumber"]:
                    m_d = re.match(r"(\d+)", str(lf["discnumber"]))
                    if m_d:
                        ld_num = int(m_d.group(1))

                # 5a. ISRC match
                if lf["isrc"]:
                    ci = re.sub(r"[^A-Za-z0-9]", "", lf["isrc"]).upper()
                    if ci in by_isrc:
                        matched_tr = by_isrc[ci]
                        m_method = "isrc"

                # 5b. Disc + Track position match
                if matched_tr is None and lt_num is not None:
                    for r_i, rt in enumerate(remote_tracks):
                        if r_i in used_indices:
                            continue
                        if rt.get("track") == lt_num and (ld_num is None or rt.get("disc") == ld_num):
                            matched_tr = rt
                            matched_idx = r_i
                            m_method = "disc_track_pos" if ld_num is not None else "track_pos"
                            break

                # 5c. Fuzzy title + duration match (especially for untagged or renumbered multi-disc files)
                if matched_tr is None:
                    local_name = lf["title"] or re.sub(r"^\d+[\s._-]+", "", os.path.splitext(lf["filename"])[0])
                    best_t_sc = 0.0
                    for r_i, rt in enumerate(remote_tracks):
                        if r_i in used_indices:
                            continue
                        tsim = text_similarity(local_name, rt.get("title"))
                        d_bonus = 0.0
                        if lf["duration_sec"] and rt.get("duration_sec"):
                            dd = abs(lf["duration_sec"] - rt["duration_sec"])
                            if dd <= 3.0:
                                d_bonus = 0.25
                            elif dd <= 8.0:
                                d_bonus = 0.12
                        comb = tsim + d_bonus
                        if comb > best_t_sc:
                            best_t_sc = comb
                            matched_tr = rt
                            matched_idx = r_i
                            m_method = "title_duration"
                    if best_t_sc < 0.55:
                        matched_tr = None
                        matched_idx = None

                if matched_tr is not None:
                    if matched_idx is not None:
                        used_indices.add(matched_idx)
                    local_cmp_title = lf["title"] or os.path.splitext(lf["filename"])[0]
                    tsim = round(text_similarity(local_cmp_title, matched_tr.get("title")), 4)
                    ddelta = (
                        round(lf["duration_sec"] - matched_tr["duration_sec"], 2)
                        if (lf["duration_sec"] is not None and matched_tr.get("duration_sec") is not None)
                        else None
                    )
                    if not lf["title"]:
                        tstatus = "missing_local_title"
                    elif ddelta is not None and abs(ddelta) > 15.0 and tsim < 0.65:
                        tstatus = "duration_and_title_diff"
                    elif tsim < 0.65:
                        tstatus = "title_diff"
                    elif ddelta is not None and abs(ddelta) > 15.0:
                        tstatus = "duration_diff"
                    else:
                        tstatus = "matched"
                    cur.execute(
                        """
                        INSERT OR REPLACE INTO track_reconciliation (
                            file_id, album_id, source, match_method, title_similarity, duration_delta_sec,
                            local_title, remote_title, local_track, remote_track, remote_disc,
                            remote_recording_id, remote_isrc, status
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            lf["file_id"],
                            aid,
                            track_src["source"],
                            m_method,
                            tsim,
                            ddelta,
                            lf["title"],
                            matched_tr.get("title"),
                            lf["tracknumber"],
                            matched_tr.get("track"),
                            matched_tr.get("disc"),
                            matched_tr.get("recording_id"),
                            matched_tr.get("isrc"),
                            tstatus,
                        ),
                    )
                else:
                    cur.execute(
                        """
                        INSERT OR REPLACE INTO track_reconciliation (
                            file_id, album_id, source, match_method, title_similarity, duration_delta_sec,
                            local_title, remote_title, local_track, remote_track, remote_disc,
                            remote_recording_id, remote_isrc, status
                        ) VALUES (?, ?, ?, 'none', NULL, NULL, ?, NULL, ?, NULL, NULL, NULL, NULL, 'unmatched_track')
                        """,
                        (lf["file_id"], aid, track_src["source"], lf["title"], lf["tracknumber"]),
                    )

    conn.commit()


# ---------- Main Orchestrator ----------

def run_reconciliation(
    db_path: Path,
    cache_path: Path,
    sources: list[str],
    discogs_token: str | None = None,
    limit: int | None = None,
) -> None:
    t0 = time.monotonic()
    conn = sqlite3.connect(str(db_path))
    conn.row_factory = sqlite3.Row
    conn.executescript(RECON_SCHEMA_SQL)

    # Mark discogs live if token provided
    if discogs_token:
        conn.execute(
            "UPDATE catalog_sites SET reconciled_live = 1, notes = 'Reconciled live using supplied DISCOGS_TOKEN.' WHERE slug = 'discogs'"
        )

    albums = build_albums_table(conn)
    print(f"Prepared {len(albums)} audio directories in albums table.", flush=True)

    # Group albums by release_group_key so sibling CD1..CDn folders only query APIs once
    groups: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for a in albums:
        if not a["is_podcast"]:
            groups[a["release_group_key"]].append(a)

    group_items = list(groups.items())
    if limit:
        group_items = group_items[:limit]
    print(f"Logical music release groups to reconcile: {len(group_items)} (podcasts skipped from music DB lookup: {sum(a['is_podcast'] for a in albums)})", flush=True)

    http = CachedRateLimitedHTTP(
        cache_path,
        min_intervals={
            "musicbrainz.org": 1.12,
            "api.deezer.com": 0.16,
            "itunes.apple.com": 3.05,
            "api.discogs.com": 1.05,
        },
    )

    deezer_results: dict[str, dict[str, Any] | None] = {}
    mb_results: dict[str, dict[str, Any] | None] = {}
    itunes_results: dict[str, dict[str, Any] | None] = {}
    discogs_results: dict[str, dict[str, Any] | None] = {}

    try:
        # Phase 1: Deezer (fast! Discovers UPC/barcodes for ISRC-bearing albums!)
        if "deezer" in sources:
            t_dz = time.monotonic()
            dz_hits = 0
            for idx, (gkey, members) in enumerate(group_items, start=1):
                rep = members[0]
                res = reconcile_deezer_group(http, rep)
                deezer_results[gkey] = res
                if res:
                    dz_hits += 1
                    for m in members:
                        save_match(conn, m["id"], res)
                if idx % 50 == 0 or idx == len(group_items):
                    conn.commit()
                    print(f"[Deezer] {idx}/{len(group_items)} groups processed, {dz_hits} matched ({time.monotonic()-t_dz:.1f}s)", flush=True)

        # Phase 2: MusicBrainz + iTunes in parallel across separate hosts!
        def run_mb() -> None:
            t_mb = time.monotonic()
            mb_hits = 0
            for idx, (gkey, members) in enumerate(group_items, start=1):
                rep = members[0]
                dz = deezer_results.get(gkey)
                dz_upc = dz["remote_barcode"] if (dz and dz["confidence_tier"] in ("exact_id", "high")) else None
                res = reconcile_musicbrainz_group(http, rep, deezer_upc=dz_upc)
                mb_results[gkey] = res
                if res:
                    mb_hits += 1
                if idx % 40 == 0 or idx == len(group_items):
                    print(f"[MusicBrainz] {idx}/{len(group_items)} groups processed, {mb_hits} matched ({time.monotonic()-t_mb:.1f}s)", flush=True)

        def run_itunes() -> None:
            t_it = time.monotonic()
            it_hits = 0
            for idx, (gkey, members) in enumerate(group_items, start=1):
                rep = members[0]
                # If MusicBrainz already ran for this group and found an Apple Music ID, use it
                apple_hint = None
                mb = mb_results.get(gkey)
                if mb:
                    for uo in mb.get("urls") or []:
                        if uo.get("site") == "apple_music":
                            _, ext_id = classify_url_site(uo["url"])
                            if ext_id:
                                apple_hint = ext_id
                                break
                res = reconcile_itunes_group(http, rep, apple_id_hint=apple_hint)
                itunes_results[gkey] = res
                if res:
                    it_hits += 1
                if idx % 40 == 0 or idx == len(group_items):
                    print(f"[iTunes] {idx}/{len(group_items)} groups processed, {it_hits} matched ({time.monotonic()-t_it:.1f}s)", flush=True)

        def run_discogs() -> None:
            if not discogs_token:
                return
            t_dc = time.monotonic()
            dc_hits = 0
            for idx, (gkey, members) in enumerate(group_items, start=1):
                rep = members[0]
                dz = deezer_results.get(gkey)
                dz_upc = dz["remote_barcode"] if (dz and dz["confidence_tier"] in ("exact_id", "high")) else None
                res = reconcile_discogs_group(http, rep, discogs_token, deezer_upc=dz_upc)
                discogs_results[gkey] = res
                if res:
                    dc_hits += 1
                if idx % 40 == 0 or idx == len(group_items):
                    print(f"[Discogs] {idx}/{len(group_items)} groups processed, {dc_hits} matched ({time.monotonic()-t_dc:.1f}s)", flush=True)

        tasks = []
        with concurrent.futures.ThreadPoolExecutor(max_workers=3) as pool:
            if "musicbrainz" in sources:
                tasks.append(pool.submit(run_mb))
            if "itunes" in sources:
                tasks.append(pool.submit(run_itunes))
            if "discogs" in sources and discogs_token:
                tasks.append(pool.submit(run_discogs))
            for fut in concurrent.futures.as_completed(tasks):
                fut.result()

        # Phase 3: Cross-fill gaps using newly discovered IDs between MusicBrainz, Discogs, and iTunes!
        cross_filled = 0
        for gkey, members in group_items:
            rep = members[0]
            mb = mb_results.get(gkey)
            dc = discogs_results.get(gkey)
            it = itunes_results.get(gkey)

            # 3a. If MusicBrainz found a Discogs release URL and Discogs missed, fetch it directly!
            if "discogs" in sources and discogs_token and dc is None and mb is not None:
                for uo in mb.get("urls") or []:
                    if uo.get("site") == "discogs":
                        m_rel = re.search(r"discogs\.com/release/(\d+)", uo["url"], re.I)
                        if m_rel:
                            res = reconcile_discogs_group(http, rep, discogs_token, discogs_id_hint=m_rel.group(1))
                            if res:
                                res["match_method"] = "mb_url_rel->discogs_id"
                                discogs_results[gkey] = res
                                cross_filled += 1
                            break

            # 3b. If Discogs found a barcode and MusicBrainz missed, try MB lookup by Discogs barcode!
            if "musicbrainz" in sources and mb is None and dc is not None and dc.get("remote_barcode"):
                res = reconcile_musicbrainz_group(http, rep, deezer_upc=dc["remote_barcode"])
                if res:
                    res["match_method"] = "discogs_barcode->mb"
                    mb_results[gkey] = res
                    cross_filled += 1

            # 3c. If MusicBrainz found an Apple Music ID and iTunes missed, look it up directly!
            if "itunes" in sources and it is None and mb is not None:
                for uo in mb.get("urls") or []:
                    if uo.get("site") == "apple_music":
                        _, ext_id = classify_url_site(uo["url"])
                        if ext_id:
                            res = reconcile_itunes_group(http, rep, apple_id_hint=ext_id)
                            if res:
                                itunes_results[gkey] = res
                                cross_filled += 1
                            break

        if cross_filled:
            print(f"[Cross-fill] Filled {cross_filled} additional cross-site matches!", flush=True)

        # Persist MusicBrainz, iTunes, and Discogs matches
        for gkey, members in group_items:
            for store in (mb_results, itunes_results, discogs_results):
                res = store.get(gkey)
                if res:
                    for m in members:
                        save_match(conn, m["id"], res)
        conn.commit()

        print("Computing cross-site links, track alignments, and tag discrepancies...", flush=True)
        compute_diffs_and_track_alignment(conn, albums)
        conn.execute("ANALYZE;")
        conn.commit()
    finally:
        http.close()
        conn.close()

    elapsed = time.monotonic() - t0
    print(f"Reconciliation finished in {elapsed:.1f}s. HTTP stats: {dict(http.stats)}", flush=True)


def main() -> None:
    parser = argparse.ArgumentParser(description="Reconcile music_catalog.db tags with online music catalog APIs.")
    parser.add_argument(
        "--db",
        type=Path,
        default=Path(__file__).resolve().parent / "music_catalog.db",
        help="Path to music_catalog.db",
    )
    parser.add_argument(
        "--cache",
        type=Path,
        default=Path(__file__).resolve().parent / "reconcile_cache.db",
        help="Path to HTTP JSON cache DB",
    )
    parser.add_argument(
        "--sources",
        type=str,
        default="deezer,musicbrainz,itunes,discogs",
        help="Comma-separated sources to reconcile (default: deezer,musicbrainz,itunes,discogs)",
    )
    parser.add_argument(
        "--discogs-token",
        type=str,
        default=os.environ.get("DISCOGS_TOKEN"),
        help="Optional Discogs Personal Access Token (or set DISCOGS_TOKEN env var)",
    )
    parser.add_argument(
        "--limit",
        type=int,
        default=None,
        help="Optional limit on number of album groups (for quick testing)",
    )
    args = parser.parse_args()
    sources = [s.strip().lower() for s in args.sources.split(",") if s.strip()]
    run_reconciliation(args.db, args.cache, sources, discogs_token=args.discogs_token, limit=args.limit)


if __name__ == "__main__":
    main()
