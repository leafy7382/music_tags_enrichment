#!/usr/bin/env python3
"""Build linked alternative staging database `proposed_enrichment.db` from `music_catalog.db`.

STRICTLY READ-ONLY with respect to BOTH `$HOME/Music` AND `music_catalog.db`:
  - Never opens any audio files on disk.
  - Opens `music_catalog.db` in read-only SQLite URI mode (`?mode=ro`).
  - Writes all proposed tag enrichments, foreign-FLAC profiles & promotion plans,
    classical WORK/PART/MOVEMENT proposals, and human-review queues into a
    separate linked database: `proposed_enrichment.db`.

Enforced Tagging Policies (staged for human review — NOT written to files):
  1. AcoustID + Multi-Source + Gemini-Decision-2 gated reconciliation provenance.
  2. DATE = release/reissue date of this edition; ORIGINALDATE = original recording / first-release year.
  3. Performers strictly in ARTIST / ALBUMARTIST; non-performing composers strictly in COMPOSER
     (stripping multi-line Qobuz role pollution and fixing swapped composer/artist tags).
  4. Foreign-only & hybrid FLAC deep profiling + clean Vorbis/Picture promotion proposals
     (preferring Unicode foreign ID3 over lossy RIFF INFO; decoding CP950 Big5 & normalizing
     fullwidth Latin sort tags; cleaning Latin-1 '?' Discogs WXXX URLs; skipping 'Unknown' noise).
  5. Classical WORK / PART / MOVEMENTNUMBER / MOVEMENTTOTAL / MOVEMENTNAME / GROUPING issue
     identification and structured parsing proposals across all classical tracks.
  6. Human-in-the-loop review status (`pending_review` / `pending`) and file concurrency guards
     (`source_file_id`, `file_size`, `mtime_ns`) on every row.
"""

from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import json
import os
import re
import sqlite3
import time
import unicodedata
from collections import Counter, defaultdict
from difflib import SequenceMatcher
from pathlib import Path
from typing import Any

from audio_io import (
    NEVER_SPLIT,
    canonicalize_entity_name,
    canonicalize_label_name,
    clean_unicode_text,
    dedup_preserve,
    normalize_genre,
    sanitize_barcode,
    sanitize_catalognumber,
    sanitize_date,
    separate_production_credits,
    split_multivalue_artists,
)

# ---------- Classical Composer / Performer Rules ----------

# Non-performing classical composers (should live strictly in COMPOSER, not ARTIST/ALBUMARTIST)
DEAD_CLASSICAL_COMPOSERS: dict[str, str] = {
    "johann sebastian bach": "Johann Sebastian Bach",
    "j s bach": "Johann Sebastian Bach",
    "j.s. bach": "Johann Sebastian Bach",
    "bach": "Johann Sebastian Bach",
    "ludwig van beethoven": "Ludwig van Beethoven",
    "beethoven": "Ludwig van Beethoven",
    "wolfgang amadeus mozart": "Wolfgang Amadeus Mozart",
    "mozart": "Wolfgang Amadeus Mozart",
    "frederic chopin": "Frédéric Chopin",
    "frederic francois chopin": "Frédéric Chopin",
    "chopin": "Frédéric Chopin",
    "franz schubert": "Franz Schubert",
    "franz peter schubert": "Franz Schubert",
    "schubert": "Franz Schubert",
    "johannes brahms": "Johannes Brahms",
    "brahms": "Johannes Brahms",
    "robert schumann": "Robert Schumann",
    "clara schumann": "Clara Schumann",
    "schumann": "Robert Schumann",
    "franz liszt": "Franz Liszt",
    "liszt": "Franz Liszt",
    "claude debussy": "Claude Debussy",
    "claude achille debussy": "Claude Debussy",
    "debussy": "Claude Debussy",
    "maurice ravel": "Maurice Ravel",
    "ravel": "Maurice Ravel",
    "pyotr ilyich tchaikovsky": "Pyotr Ilyich Tchaikovsky",
    "piotr ilyich tchaikovsky": "Pyotr Ilyich Tchaikovsky",
    "peter ilyich tchaikovsky": "Pyotr Ilyich Tchaikovsky",
    "peter tchaikovsky": "Pyotr Ilyich Tchaikovsky",
    "pyotr tchaikovsky": "Pyotr Ilyich Tchaikovsky",
    "piotr tchaikovsky": "Pyotr Ilyich Tchaikovsky",
    "tchaikovsky": "Pyotr Ilyich Tchaikovsky",
    "tschaikowsky": "Pyotr Ilyich Tchaikovsky",
    "sergei rachmaninoff": "Sergei Rachmaninoff",
    "sergei rachmaninov": "Sergei Rachmaninoff",
    "sergey rachmaninov": "Sergei Rachmaninoff",
    "rachmaninoff": "Sergei Rachmaninoff",
    "rachmaninov": "Sergei Rachmaninoff",
    "antonin dvorak": "Antonín Dvořák",
    "dvorak": "Antonín Dvořák",
    "gustav mahler": "Gustav Mahler",
    "mahler": "Gustav Mahler",
    "richard strauss": "Richard Strauss",
    "strauss": "Richard Strauss",
    "edvard grieg": "Edvard Grieg",
    "edvard hagerup grieg": "Edvard Grieg",
    "grieg": "Edvard Grieg",
    "dmitri shostakovich": "Dmitri Shostakovich",
    "dimitri chostakovitch": "Dmitri Shostakovich",
    "dmitry shostakovich": "Dmitri Shostakovich",
    "shostakovich": "Dmitri Shostakovich",
    "sergei prokofiev": "Sergei Prokofiev",
    "prokofiev": "Sergei Prokofiev",
    "bela bartok": "Béla Bartók",
    "bartok": "Béla Bartók",
    "antonio vivaldi": "Antonio Vivaldi",
    "vivaldi": "Antonio Vivaldi",
    "felix mendelssohn": "Felix Mendelssohn",
    "mendelssohn": "Felix Mendelssohn",
    "carl maria von weber": "Carl Maria von Weber",
    "weber": "Carl Maria von Weber",
    "giuseppe verdi": "Giuseppe Verdi",
    "verdi": "Giuseppe Verdi",
    "niccolo paganini": "Niccolò Paganini",
    "nicolo paganini": "Niccolò Paganini",
    "paganini": "Niccolò Paganini",
    "jules massenet": "Jules Massenet",
    "massenet": "Jules Massenet",
    "erik satie": "Erik Satie",
    "satie": "Erik Satie",
    "gabriel faure": "Gabriel Fauré",
    "gabriel urbain faure": "Gabriel Fauré",
    "faure": "Gabriel Fauré",
    "enrique granados": "Enrique Granados",
    "granados": "Enrique Granados",
    "alexander scriabin": "Alexander Scriabin",
    "scriabin": "Alexander Scriabin",
    "joseph haydn": "Joseph Haydn",
    "franz joseph haydn": "Joseph Haydn",
    "haydn": "Joseph Haydn",
    "george frideric handel": "George Frideric Handel",
    "handel": "George Frideric Handel",
    "francois couperin": "François Couperin",
    "couperin": "François Couperin",
    "niels gade": "Niels W. Gade",
    "niels w gade": "Niels W. Gade",
    "gade": "Niels W. Gade",
    "fritz kreisler": "Fritz Kreisler",
    "edward elgar": "Edward Elgar",
    "elgar": "Edward Elgar",
    "camille saint saens": "Camille Saint-Saëns",
    "saint saens": "Camille Saint-Saëns",
    "alban berg": "Alban Berg",
    "modest mussorgsky": "Modest Mussorgsky",
    "modest petrovich mussorgsky": "Modest Mussorgsky",
    "mussorgsky": "Modest Mussorgsky",
    "nikolai rimsky korsakov": "Nikolai Rimsky-Korsakov",
    "rimsky korsakoff": "Nikolai Rimsky-Korsakov",
    "rimsky korsakov": "Nikolai Rimsky-Korsakov",
    "francis poulenc": "Francis Poulenc",
    "poulenc": "Francis Poulenc",
    "william walton": "William Walton",
    "heitor villa lobos": "Heitor Villa-Lobos",
    "samuel barber": "Samuel Barber",
    "ralph vaughan williams": "Ralph Vaughan Williams",
    "agustin barrios mangore": "Agustín Barrios Mangoré",
    "arnold schoenberg": "Arnold Schoenberg",
    "anton webern": "Anton Webern",
    "luigi nono": "Luigi Nono",
    "karlheinz stockhausen": "Karlheinz Stockhausen",
    "pierre boulez": "Pierre Boulez",
    "jean sibelius": "Jean Sibelius",
    "anton bruckner": "Anton Bruckner",
    "richard wagner": "Richard Wagner",
    "giacomo puccini": "Giacomo Puccini",
    "gioachino rossini": "Gioachino Rossini",
    "domenico scarlatti": "Domenico Scarlatti",
    "henry purcell": "Henry Purcell",
    "isaac albeniz": "Isaac Albéniz",
    "manuel de falla": "Manuel de Falla",
    "de falla": "Manuel de Falla",
    "reynaldo hahn": "Reynaldo Hahn",
    "karol szymanowski": "Karol Szymanowski",
    "ernest chausson": "Ernest Chausson",
    "chausson": "Ernest Chausson",
    "carl orff": "Carl Orff",
    "orff": "Carl Orff",
    "nino rota": "Nino Rota",
    "rota": "Nino Rota",
    "arvo part": "Arvo Pärt",
    "gustav holst": "Gustav Holst",
    "holst": "Gustav Holst",
    "einojuhani rautavaara": "Einojuhani Rautavaara",
    "rautavaara": "Einojuhani Rautavaara",
    "max bruch": "Max Bruch",
    "bruch": "Max Bruch",
    "pablo de sarasate": "Pablo de Sarasate",
    "sarasate": "Pablo de Sarasate",
    "henri wieniawski": "Henri Wieniawski",
    "wieniawski": "Henri Wieniawski",
    "edouard lalo": "Édouard Lalo",
    "lalo": "Édouard Lalo",
    "paul dukas": "Paul Dukas",
    "dukas": "Paul Dukas",
    "emmanuel chabrier": "Emmanuel Chabrier",
    "chabrier": "Emmanuel Chabrier",
    "darius milhaud": "Darius Milhaud",
    "milhaud": "Darius Milhaud",
    "olivier messiaen": "Olivier Messiaen",
    "messiaen": "Olivier Messiaen",
    "cesar franck": "César Franck",
    "franck": "César Franck",
    "hector berlioz": "Hector Berlioz",
    "berlioz": "Hector Berlioz",
    "georges bizet": "Georges Bizet",
    "bizet": "Georges Bizet",
    "charles gounod": "Charles Gounod",
    "gounod": "Charles Gounod",
    "leo delibes": "Léo Delibes",
    "delibes": "Léo Delibes",
    "jacques offenbach": "Jacques Offenbach",
    "offenbach": "Jacques Offenbach",
    "gaetano donizetti": "Gaetano Donizetti",
    "donizetti": "Gaetano Donizetti",
    "vincenzo bellini": "Vincenzo Bellini",
    "bellini": "Vincenzo Bellini",
    "christoph willibald gluck": "Christoph Willibald Gluck",
    "gluck": "Christoph Willibald Gluck",
    "giovanni battista pergolesi": "Giovanni Battista Pergolesi",
    "pergolesi": "Giovanni Battista Pergolesi",
    "tomaso albinoni": "Tomaso Albinoni",
    "albinoni": "Tomaso Albinoni",
    "johann pachelbel": "Johann Pachelbel",
    "pachelbel": "Johann Pachelbel",
    "georg philipp telemann": "Georg Philipp Telemann",
    "telemann": "Georg Philipp Telemann",
    "arcangelo corelli": "Arcangelo Corelli",
    "corelli": "Arcangelo Corelli",
    "claudio monteverdi": "Claudio Monteverdi",
    "monteverdi": "Claudio Monteverdi",
    "jean philippe rameau": "Jean-Philippe Rameau",
    "rameau": "Jean-Philippe Rameau",
    "jean baptiste lully": "Jean-Baptiste Lully",
    "lully": "Jean-Baptiste Lully",
    "luigi boccherini": "Luigi Boccherini",
    "boccherini": "Luigi Boccherini",
    "ottorino respighi": "Ottorino Respighi",
    "respighi": "Ottorino Respighi",
    "joaquin rodrigo": "Joaquín Rodrigo",
    "rodrigo": "Joaquín Rodrigo",
    "alexander borodin": "Alexander Borodin",
    "borodin": "Alexander Borodin",
    "alexander glazunov": "Alexander Glazunov",
    "glazunov": "Alexander Glazunov",
    "leos janacek": "Leoš Janáček",
    "janacek": "Leoš Janáček",
    "bedrich smetana": "Bedřich Smetana",
    "smetana": "Bedřich Smetana",
    "zoltan kodaly": "Zoltán Kodály",
    "kodaly": "Zoltán Kodály",
    "carl nielsen": "Carl Nielsen",
    "nielsen": "Carl Nielsen",
    "aaron copland": "Aaron Copland",
    "copland": "Aaron Copland",
    "george gershwin": "George Gershwin",
    "gershwin": "George Gershwin",
    "eugene ysaye": "Eugène Ysaÿe",
    "ysaye": "Eugène Ysaÿe",
    "francisco tarrega": "Francisco Tárrega",
    "tarrega": "Francisco Tárrega",
    "fernando sor": "Fernando Sor",
    "mauro giuliani": "Mauro Giuliani",
    "jule styne": "Jule Styne",
    "johann strauss": "Johann Strauss II",
    "johann strauss ii": "Johann Strauss II",
    "johann strauss jr": "Johann Strauss II",
    "johann strauss i": "Johann Strauss I",
    "johann strauss sr": "Johann Strauss I",
    "josef strauss": "Josef Strauss",
    "joseph strauss": "Josef Strauss",
    "leopold mozart": "Leopold Mozart",
    "otto nicolai": "Otto Nicolai",
    "giacomo manzoni": "Giacomo Manzoni",
    "fryderyk chopin": "Frédéric Chopin",
    "ferencz liszt": "Franz Liszt",
    "pyotr illitch tchaikovski": "Pyotr Ilyich Tchaikovsky",
    "sergey vassilievich rachmaninoff": "Sergei Rachmaninoff",
    "serge rachmaninoff": "Sergei Rachmaninoff",
    "dimitri shostakovitch": "Dmitri Shostakovich",
    "sergei sergeievitch prokofiev": "Sergei Prokofiev",
    "serge prokofiev": "Sergei Prokofiev",
    "serge prokofiey": "Sergei Prokofiev",
    "alexander nikolayevich scriabin": "Alexander Scriabin",
    "charles camille saint saens": "Camille Saint-Saëns",
    "henryk wieniawski": "Henryk Wieniawski",
    "tomaso giovanni albinoni": "Tomaso Albinoni",
    "gang chen": "Gang Chen",
    "chen gang": "Gang Chen",
    "zhanhao he": "Zhanhao He",
    "he zhanhao": "Zhanhao He",
    "giuseppe tartini": "Giuseppe Tartini",
    "frederick delius": "Frederick Delius",
    "joseph canteloube": "Joseph Canteloube",
    "oscar ahnfelt": "Oscar Ahnfelt",
    "william henry monk": "William Henry Monk",
    "ole bull": "Ole Bull",
    "lina sandell": "Lina Sandell",
    "hans leo hassler": "Hans Leo Hassler",
    "moritz moszkowski": "Moritz Moszkowski",
    "henri vieuxtemps": "Henri Vieuxtemps",
    "engelbert humperdinck": "Engelbert Humperdinck",
}

# Composers who may also perform/conduct on recordings in this library:
# NEVER auto-stripped from ARTIST/ALBUMARTIST when performing, but recognized in COMPOSER canonicalization/extraction.
EXTRA_COMPOSER_CANONICAL: dict[str, str] = {
    "igor stravinsky": "Igor Stravinsky",
    "igor feodorovich stravinsky": "Igor Stravinsky",
    "stravinsky": "Igor Stravinsky",
    "pierre boulez": "Pierre Boulez",
    "boulez": "Pierre Boulez",
    "leonard bernstein": "Leonard Bernstein",
    "benjamin britten": "Benjamin Britten",
    "astor piazzolla": "Astor Piazzolla",
    "astor piazolla": "Astor Piazzolla",
    "ennio morricone": "Ennio Morricone",
    "bjorn eidsvag": "Bjørn Eidsvåg",
    "philip glass": "Philip Glass",
    "alexey shor": "Alexey Shor",
    "egberto gismonti": "Egberto Gismonti",
    "ernesto cordero": "Ernesto Cordero",
    "aaron jay kernis": "Aaron Jay Kernis",
    "kim andre arnesen": "Kim Andre Arnesen",
    "ola gjeilo": "Ola Gjeilo",
}

# Unified composer canonical lookup for COMPOSER resolution & spelling deduplication
ALL_CLASSICAL_COMPOSERS: dict[str, str] = {**DEAD_CLASSICAL_COMPOSERS, **EXTRA_COMPOSER_CANONICAL}
ALL_CLASSICAL_COMPOSERS["henri wieniawski"] = "Henryk Wieniawski"
ALL_CLASSICAL_COMPOSERS["wieniawski"] = "Henryk Wieniawski"

# Conductors/performers whose surnames collide with famous composers (never infer composer from them!)
CONDUCTOR_FALSE_COMPOSER_RE = re.compile(r"\bmaxim\s+(?:dmitrievich\s+)?shostakovich\b", re.I)
CHINESE_COMPOSER_ROLE_RE = re.compile(r"^\s*(.+?)\s*作曲(?:\s*[/／]\s*(.+?)\s*編曲)?\s*$")
NON_MUSICAL_TRACK_RE = re.compile(r"\b(applause|announcement|spoken|short\s+speech|introduction\s+by)\b", re.I)
ORCH_ARR_CREDIT_RE = re.compile(
    r"\b(?:orch|arr|transcr|transcribed|arranged|orchestrated)\.?\s+(?:by\s+)?([A-Za-zÀ-ÖØ-öø-ÿ\.\-\s]{3,35})",
    re.I,
)

# Composers who genuinely perform/conduct on recordings in this library
PERFORMING_COMPOSERS = {
    "igor stravinsky",
    "joe hisaishi",
    "johann johannsson",
    "pierre boulez",
    "leonard bernstein",
    "benjamin britten",
    "astor piazzolla",
    "ennio morricone",
    "philip glass",
    "劉星",
    "陳明章",
    "林生祥",
    "羅大佑",
    "伍佰",
    "黃大旺",
}

# Option 1: Canonical Orchestra, Conductor & Soloist standardization for Classical Orchestral Recordings
CANONICAL_ORCHESTRAS: dict[str, str] = {
    "berliner philharmoniker": "Berliner Philharmoniker",
    "berlin philharmonic orchestra": "Berliner Philharmoniker",
    "berlin philharmonic": "Berliner Philharmoniker",
    "wiener philharmoniker": "Wiener Philharmoniker",
    "vienna philharmonic orchestra": "Wiener Philharmoniker",
    "vienna philharmonic": "Wiener Philharmoniker",
    "wiener philharmonic orchestra": "Wiener Philharmoniker",
    "wiener symphoniker": "Wiener Symphoniker",
    "vienna symphony orchestra": "Wiener Symphoniker",
    "vienna symphony": "Wiener Symphoniker",
    "staatskapelle dresden": "Staatskapelle Dresden",
    "dresden staatskapelle": "Staatskapelle Dresden",
    "symphonieorchester des bayerischen rundfunks": "Symphonieorchester des Bayerischen Rundfunks",
    "symphonie orchester des bayerischen rundfunks": "Symphonieorchester des Bayerischen Rundfunks",
    "bavarian radio symphony orchestra": "Symphonieorchester des Bayerischen Rundfunks",
    "rundfunk sinfonieorchester berlin": "Rundfunk-Sinfonieorchester Berlin",
    "berlin radio symphony orchestra": "Rundfunk-Sinfonieorchester Berlin",
    "radio symphonie orchester berlin": "Rundfunk-Sinfonieorchester Berlin",
    "radio symphonie orchester": "Rundfunk-Sinfonieorchester Berlin",
    "royal concertgebouw orchestra": "Royal Concertgebouw Orchestra",
    "koninklijk concertgebouworkest": "Royal Concertgebouw Orchestra",
    "new york philharmonic orchestra": "New York Philharmonic",
    "new york philharmonic": "New York Philharmonic",
    "london symphony orchestra": "London Symphony Orchestra",
    "london philharmonic orchestra": "London Philharmonic Orchestra",
    "royal philharmonic orchestra": "Royal Philharmonic Orchestra",
    "new philharmonia orchestra": "New Philharmonia Orchestra",
    "philharmonia orchestra": "Philharmonia Orchestra",
    "academy of st martin in the fields": "Academy of St Martin in the Fields",
    "the cleveland orchestra": "Cleveland Orchestra",
    "cleveland orchestra": "Cleveland Orchestra",
    "chicago symphony orchestra cso": "Chicago Symphony Orchestra",
    "chicago symphony orchestra": "Chicago Symphony Orchestra",
    "the philadelphia orchestra": "Philadelphia Orchestra",
    "philadelphia orchestra": "Philadelphia Orchestra",
    "boston symphony orchestra": "Boston Symphony Orchestra",
    "minnesota orchestra": "Minnesota Orchestra",
    "the columbia symphony orchestra": "Columbia Symphony Orchestra",
    "columbia symphony orchestra": "Columbia Symphony Orchestra",
    "fort worth symphony orchestra": "Fort Worth Symphony Orchestra",
    "lucerne festival orchestra": "Lucerne Festival Orchestra",
    "leningrad philharmonic symphony orchestra": "Leningrad Philharmonic Orchestra",
    "leningrad philharmonic orchestra": "Leningrad Philharmonic Orchestra",
    "st petersburg philharmonic orchestra": "Leningrad Philharmonic Orchestra",
    "nhk symphony orchestra": "NHK Symphony Orchestra",
    "nhk orchestra japan": "NHK Symphony Orchestra",
    "nhk orchestra": "NHK Symphony Orchestra",
    "singapore symphony orchestra": "Singapore Symphony Orchestra",
    "orchestre philharmonique de radio france": "Orchestre Philharmonique de Radio France",
    "l orchestre national de l opera de monte carlo": "Orchestre National de l'Opéra de Monte-Carlo",
    "orchestre national de l opera de monte carlo": "Orchestre National de l'Opéra de Monte-Carlo",
    "monte carlo national opera orchestra": "Orchestre National de l'Opéra de Monte-Carlo",
    "orchestre philharmonique de monte carlo": "Orchestre National de l'Opéra de Monte-Carlo",
    "trondheimsolistene": "TrondheimSolistene",
    "trondheim solistene": "TrondheimSolistene",
}

CANONICAL_CONDUCTORS: dict[str, str] = {
    "herbert von karajan": "Herbert von Karajan",
    "carlos kleiber": "Carlos Kleiber",
    "leonard bernstein": "Leonard Bernstein",
    "claudio abbado": "Claudio Abbado",
    "karl bohm": "Karl Böhm",
    "otto klemperer": "Otto Klemperer",
    "bruno walter": "Bruno Walter",
    "rafael kubelik": "Rafael Kubelík",
    "sir neville marriner": "Neville Marriner",
    "neville marriner": "Neville Marriner",
    "pierre boulez": "Pierre Boulez",
    "charles dutoit": "Charles Dutoit",
    "sir john barbirolli": "John Barbirolli",
    "john barbirolli": "John Barbirolli",
    "fritz reiner": "Fritz Reiner",
    "eugene ormandy": "Eugene Ormandy",
    "evgeny mravinsky": "Evgeny Mravinsky",
    "yevgeny mravinsky": "Evgeny Mravinsky",
    "evgueni mravinski": "Evgeny Mravinsky",
    "kurt sanderling": "Kurt Sanderling",
    "eugen jochum": "Eugen Jochum",
    "carlo maria giulini": "Carlo Maria Giulini",
    "andre previn": "André Previn",
    "esa pekka salonen": "Esa-Pekka Salonen",
    "mariss jansons": "Mariss Jansons",
    "mikko franck": "Mikko Franck",
    "james levine": "James Levine",
    "christian thielemann": "Christian Thielemann",
    "maxim dmitrievich shostakovich": "Maxim Shostakovich",
    "maxim shostakovich": "Maxim Shostakovich",
    "riccardo chailly": "Riccardo Chailly",
    "kirill kondrashin": "Kirill Kondrashin",
    "eugene aynsley goossens": "Eugene Goossens",
    "eugene goossens": "Eugene Goossens",
    "franz konwitschny": "Franz Konwitschny",
    "louis fremaux": "Louis Frémaux",
    "eiji oue": "Eiji Oue",
    "rodolfo barraez": "Rodolfo Barráez",
    "mario venzago": "Mario Venzago",
    "marin alsop": "Marin Alsop",
    "lovro von matacic": "Lovro von Matačić",
    "andris veismanis": "Andris Veismanis",
    "anita brevik": "Anita Brevik",
    "charles munch": "Charles Munch",
    "giuseppe sinopoli": "Giuseppe Sinopoli",
    "igor stravinsky": "Igor Stravinsky",
}

CANONICAL_SOLOIST_FIXES: dict[str, str] = {
    "david oistrach": "David Oistrakh",
    "dame janet baker": "Janet Baker",
    "anne sophie mutter": "Anne-Sophie Mutter",
    "tamas vasary": "Tamás Vásáry",
    "krystian zimerman": "Krystian Zimerman",
    "mstislav rostropovich": "Mstislav Rostropovich",
    "maurizio pollini": "Maurizio Pollini",
}

INSTRUMENT_SOLOIST_PAREN_RE = re.compile(
    r"([A-Za-zÀ-ÖØ-öø-ÿ\.\-\s']{3,45}?)\s*\((?:piano|violin|cello|clarinet|oboe|trumpet|flute|viola|soprano|alto|mezzo-soprano|tenor|baritone|bass|organ|harpsichord|guitar)\)",
    re.I,
)
DIRECTED_FROM_KEYBOARD_RE = re.compile(
    r"directed\s+from\s+the\s+(?:piano|violin|keyboard)\s+by\s+([A-Za-zÀ-ÖØ-öø-ÿ\.\-\s']{3,35}?)(?:\s*[/,\-]|$)",
    re.I,
)
NON_SOLOIST_CHOIR_RE = re.compile(r"\b(?:choir|chorus|chor\b|ch[oœ]eur|singverein|singers|jentekor|konzertvereinigung|knabenchor)\b", re.I)
NON_SOLOIST_ORCH_FRAGMENT_RE = re.compile(r"\b(?:orchest\w*|philharm\w*|symphon\w*|sinfon\w*|kapelle|ensemble|quartet|trio|academy)\b", re.I)
SOLO_PIECE_TITLE_RE = re.compile(
    r"\b(?:piano\s+sonata|sonata\s+(?:no\.?\s*\d+|in\s+)|ballade|fantasias?|intermezzi|"
    r"songs\s+without\s+words|grand\s+duo|nocturne|pr[eé]lude|etude|[eé]tude|impromptu|"
    r"moments?\s+musicaux|vals(?:e|es)\s+nobles|gaspard\s+de\s+la\s+nuit)\b",
    re.I,
)

GARBAGE_VALUES = {
    "unknown", "unknown composer", "unknown genre", "unknown artist", "not applicable", "n/a", "none",
}

# Genre normalizations for localized CJK/French leaks & typos on Jazz/Western albums (aligning to library majority)
GENRE_NORMALIZATION_MAP: dict[str, tuple[str, str]] = {
    "後波普爵士": ("Jazz", "Align Traditional Chinese jazz subgenre '後波普爵士' (Post-Bop Jazz) to library majority 'Jazz'"),
    "jezz": ("Jazz", "Fix misspelled genre typo 'Jezz' -> 'Jazz'"),
    "jazz contemporain": ("Jazz", "Align French genre 'Jazz contemporain' to library majority 'Jazz'"),
    "jazz vocal": ("Vocal Jazz", "Normalize 'Jazz vocal' -> 'Vocal Jazz'"),
}

ROMAN_MAP = {
    "I": 1, "II": 2, "III": 3, "IV": 4, "V": 5, "VI": 6, "VII": 7, "VIII": 8,
    "IX": 9, "X": 10, "XI": 11, "XII": 12, "XIII": 13, "XIV": 14, "XV": 15,
    "XVI": 16, "XVII": 17, "XVIII": 18, "XIX": 19, "XX": 20, "XXI": 21,
    "XXII": 22, "XXIII": 23, "XXIV": 24, "XXV": 25, "XXVI": 26, "XXVII": 27,
    "XXVIII": 28, "XXIX": 29, "XXX": 30, "XXXI": 31, "XXXII": 32,
}

CATALOG_ID_RE = re.compile(
    r"\b("
    r"Op\.?\s*\d+(?:\s*,?\s*No\.?\s*\d+)?(?:\s*[a-z])?"
    r"|Op\.?\s*posth\.?(?:\s*\d+)?"
    r"|BWV\s*\d+[a-z]?"
    r"|K\.?\s*\d+[a-z]?"
    r"|KV\.?\s*\d+[a-z]?"
    r"|D\.?\s*\d+[a-z]?"
    r"|Hob\.?\s*[IVX]+\s*:\s*\d+"
    r"|RV\.?\s*\d+"
    r"|S\.?\s*\d+(?:/\d+)?"
    r"|WoO\.?\s*\d+"
    r"|L\.?\s*\d+"
    r"|HWV\.?\s*\d+"
    r"|FP\.?\s*\d+"
    r"|Sz\.?\s*\d+"
    r"|B\.?\s*\d+"
    r"|WWV\s*\d+"
    r"|Anh\.?\s*\d+"
    r")\b",
    re.I,
)

COMPOSER_PREFIX_RE = re.compile(
    r"^\s*([A-Za-zÀ-ÖØ-öø-ÿ\.\-\s']{3,45}?)\s*:\s+(.+)$"
)

BARE_MVT_TEMPO_RE = re.compile(
    r"^\s*(?:([IVX]{1,4})|(\d{1,2}))?\s*[\.\):\-]?\s*"
    r"(Allegro|Adagio|Andante|Presto|Vivace|Largo|Lento|Moderato|Scherzo|Rondo|Rond[oò]|"
    r"Menuetto|Minuetto|Finale|Maestoso|Grave|Larghetto|Andantino|Allegretto|Molto|Poco|"
    r"Assai|Prestissimo|Sostenuto|Cantabile|Praeludium|Pr[eé]lude|Allemande|Courante|"
    r"Sarabande|Gigue|Bourr[eé]e|Gavotte|Menuet|Fugue|Fuga|Aria|Variatio|Kyrie|Gloria|"
    r"Credo|Sanctus|Benedictus|Agnus|Dies|Lacrimosa|Rex|Confutatis|Introitus|Offertorium|"
    r"Trauermarsch|St[uü]rmisch|Im\s+Tempo|Sehr\s+langsam|Lebhaft|Langsam|Rasch|M[aä]ssig|"
    r"Nicht\s+zu\s+schnell|Bewegt|No\.\s*\d+)\b",
    re.I,
)

INVERTED_BRACKET_WORK_RE = re.compile(
    r"^\s*(?:([IVX]{1,4})|(\d{1,2}))\.\s+(.+?)\s*\[([^\[\]]{6,120})\]\s*$"
)

THREE_LEVEL_PART_RE = re.compile(
    r"^(.+?)\s*(?:/|-|–|—|:|,)\s*((?:Book|Part|Act|Acte|Akt|Livre|Heft|Band|Vol\.?|Suite)\s+[IVX\d]+)\s*(?:[-–—:/,]\s*|\s+)(.+)$",
    re.I,
)

SPLIT_WORK_MVT_PATTERNS = [
    # "Work - I. Movement" or "Work: I. Movement" or "Work - 1. Movement" or "Work: 1. Movement"
    re.compile(r"^(.+?)\s*(?::|\s[-–—]\s|\s/\s)\s*([IVX]{1,6})\.\s+(.+)$"),
    re.compile(r"^(.+?)\s*(?::|\s[-–—]\s|\s/\s)\s*(\d{1,2})\.\s+(.+)$"),
    # "Work - No. 1 in C Major..."
    re.compile(r"^(.+?)\s*(?::|\s[-–—]\s)\s*(No\.?\s*(\d{1,2})\b.*)$", re.I),
    # "Work 1. Movement" (space-only delimiter before numbered movement, e.g. "Suite No. 2 5. Popular Song")
    re.compile(r"^(.{8,}?)\s+(\d{1,2})\.\s+([A-ZÀ-Ü\"“].+)$"),
    re.compile(r"^(.{8,}?)\s+([IVX]{1,6})\.\s+([A-ZÀ-Ü\"“].+)$"),
    # "Work: Movement" or "Work - Movement" where right side starts with tempo/movement word or quotes
    re.compile(r"^(.{6,}?)\s*(?::|\s[-–—]\s)\s*([A-ZÀ-Ü\"“‘].+)$"),
]

# Patterns for inferring original recording year from album title/folder
YEAR_IN_TITLE_RE = re.compile(r"\b(19[2-9]\d|20[0-2]\d)\b")
YEAR_RANGE_RE = re.compile(r"(?<!\d)(19\d\d|20\d\d)\s*[-–—~～/]\s*(19\d\d|20\d\d)(?!\d)")
DISCOGS_URL_ID_RE = re.compile(r"discogs\.com/(release|master)/(\d+)", re.I)

# Script-consistency guards (User Decision #4)
CJK_KANA_RE = re.compile(r"[\u4e00-\u9fff\u3040-\u30ff]")
NON_WESTERN_SCRIPT_RE = re.compile(r"[\u4e00-\u9fff\u3040-\u30ff\uac00-\ud7af\u0400-\u04ff]")
FOLDER_YEAR_PREFIX_RE = re.compile(r"^(19\d\d|20\d\d)[-_ ]")
DIRTY_LOCAL_ALBUM_RE = re.compile(r"(?:^CD\d|^DISK\d|^DISC\s*\d|_|[\r\n]|\(\(|^[A-Z]{5,}\s+)")
ROON_PART_PREFIX_RE = re.compile(
    r"^\s*((?:Part|Act|Acte|Akt|Scene|Tableau|Book|Livre|Heft)\s+[IVX\d]+)\s*(?:[\.:–—-]\s*|\s+)(.+)$",
    re.I,
)
ROON_MVT_NUM_RE = re.compile(r"^\s*(?:([IVX]{1,4})|(\d{1,2}))\.\s+(.+)$")


def is_asian_release(alb: dict[str, Any]) -> bool:
    """Detect whether an album is an East Asian / CJK / Japanese release."""
    if alb.get("is_cjk") or alb.get("is_japanese"):
        return True
    if alb.get("primary_genre_category") in ("chinese_pop_folk", "chinese_traditional_orchestral", "japanese_pop_ost"):
        return True
    if CJK_KANA_RE.search(alb.get("dir_path") or "") or CJK_KANA_RE.search(alb.get("local_album") or ""):
        return True
    return False


def passes_script_guard(text: str | None, is_asian: bool) -> bool:
    """Reject CJK/Kana/Hangul/Cyrillic streaming anomalies on Western releases (and Cyrillic/Hangul leaks)."""
    if not text or not text.strip():
        return False
    if not is_asian and NON_WESTERN_SCRIPT_RE.search(text):
        return False
    # Even on Asian releases, reject unexpected Cyrillic/Hangul localization leaks
    if re.search(r"[\u0400-\u04ff\uac00-\ud7af]", text):
        return False
    return True


def is_clean_roon_album_title(
    roon_title: str | None,
    local_album: str | None,
    is_classical: bool,
    is_asian: bool,
) -> bool:
    """Validate that a confirmed Roon album title is clean, script-consistent, and not a terse/echo anomaly."""
    if not passes_script_guard(roon_title, is_asian):
        return False
    rt = (roon_title or "").strip()
    loc = (local_album or "").strip()
    if rt.lower() in GARBAGE_VALUES:
        return False
    # Guard 1: reject folder-year echo prefix (e.g., '2006-亞洲之風精選' when local is '亞洲之風精選')
    if FOLDER_YEAR_PREFIX_RE.match(rt) and not FOLDER_YEAR_PREFIX_RE.match(loc):
        return False
    # Guard 2: reject overly terse bare dead-composer title on classical albums (e.g., 'Schubert')
    if is_classical and is_dead_composer(rt):
        return False
    # Guard 3: on Asian releases, never downgrade native CJK/Kana local title to pure Latin translation
    if is_asian and CJK_KANA_RE.search(loc) and not CJK_KANA_RE.search(rt):
        return False
    return True


def clean_roon_artist_for_albumartist(
    roon_artist: str | None,
    is_classical: bool,
    is_asian: bool,
    is_comp_prob: float | None,
) -> str | None:
    """Validate & normalize Roon performer-first ALBUMARTIST under Rule #3 + Script Guard."""
    if not passes_script_guard(roon_artist, is_asian):
        return None
    ra = (roon_artist or "").strip()
    if ra.lower() in GARBAGE_VALUES:
        return None
    if ra.lower() in ("various artists", "various") and (is_comp_prob or 0) < 0.70:
        return None
    # Strip any rare dead-composer leakage (Roon only has 1.8%, but enforce Rule #3 strictly)
    parts = [p.strip() for p in re.split(r"\s*/\s*|\s*;\s*", ra) if p.strip()]
    clean_parts: list[str] = []
    for p in parts:
        # Handle tight 'A/B' performer pairs (e.g., 'Aage Kvalbein/Iver Kleive') without breaking short acronyms
        if is_classical and is_dead_composer(re.sub(r"\s*\([^)]*\)\s*", " ", p).strip()):
            continue
        if p.lower() in GARBAGE_VALUES:
            continue
        if p not in clean_parts:
            clean_parts.append(p)
    if not clean_parts:
        return None
    return " / ".join(clean_parts) if len(clean_parts) > 1 else clean_parts[0]


def parse_roon_movement_fields(roon_mvt: str | None) -> dict[str, Any]:
    """Extract optional 3-level SECTION (Act/Book/Part), MOVEMENTNUMBER, numbering_style, and bare MOVEMENTNAME from Roon."""
    raw = (roon_mvt or "").strip()
    if not raw:
        return {"section": None, "mvt_num": None, "mvt_name": None, "style": None}
    section = None
    rest = raw
    m_part = ROON_PART_PREFIX_RE.match(rest)
    if m_part:
        section = m_part.group(1).strip()
        rest = m_part.group(2).strip()
    m_num = ROON_MVT_NUM_RE.match(rest)
    if m_num:
        mnum, nstyle = roman_or_int(m_num.group(1) or m_num.group(2))
        mname = m_num.group(3).strip()
        return {"section": section, "mvt_num": mnum, "mvt_name": mname, "style": nstyle}
    return {"section": section, "mvt_num": None, "mvt_name": rest, "style": None}


ALREADY_NUMBERED_MVT_RE = re.compile(
    r"^(?:[IVX]{1,4}\.\s|\d{1,2}\.\s|No\.?\s*\d|Et[üu]de\s+[IVX\d]|Variatio\s+\d|"
    r"(?:First|Second|Third|Fourth|Fifth|Sixth)\s+movement|\[Excerpt\])",
    re.I,
)


def format_dual_classical_fields(
    work: str | None,
    section: str | None,
    mvt_num: int | None,
    raw_mvt_name: str | None,
) -> tuple[str | None, str | None, str | None]:
    """Format dual-compatible classical tags for BOTH Roon AND Apple Music / MusicBrainz Picard.

    Returns (roon_part, apple_movement_name, grouping):
      - SECTION (passed in): 3-level Act/Book/Part/Tableau for Roon (ignored by Apple/Picard).
      - PART (roon_part): movement name WITH movement number for Roon (which never prepends MOVEMENTNUMBER).
      - MOVEMENTNAME (apple_movement_name): movement name WITHOUT duplicate number for Apple/Picard
        (which auto-prepends MOVEMENTNUMBER); prefixes `Section: ` on 3-level works so Apple retains Act/Book context.
      - GROUPING: `Work — Section` (or `Work`) for legacy iTunes/Plex/Navidrome players.
    """
    grp = f"{work} — {section}" if (work and section) else work
    raw = (raw_mvt_name or "").strip()
    if not raw:
        return None, None, grp

    # Strip any accidental leading '1. ' / 'I. ' when movement number is tracked separately
    base_mvt = raw
    if mvt_num is not None:
        m_lead = ROON_MVT_NUM_RE.match(base_mvt)
        if m_lead:
            base_mvt = m_lead.group(3).strip()

    # Roon PART: include movement number unless movement already carries a numeral/label
    if mvt_num is not None and not ALREADY_NUMBERED_MVT_RE.match(base_mvt):
        roon_part = f"{mvt_num}. {base_mvt}"
    else:
        roon_part = base_mvt

    # Apple/Picard MOVEMENTNAME: unnumbered; retain 3-level section context if present
    if section and not base_mvt.lower().startswith(section.lower()):
        apple_mvt = f"{section}: {base_mvt}"
    else:
        apple_mvt = base_mvt

    return roon_part, apple_mvt, grp


# Item 5B: Canonical Tag Key -> Target Container Field Mapping (FLAC Vorbis UTF-8 | DSF ID3v2.4 UTF-8 | M4A MP4 Atoms)
TAG_FORMAT_MAPPINGS: dict[str, tuple[str, str, str]] = {
    # canonical_key: (vorbis_key, id3v24_utf8_frame, mp4_atom)
    "TITLE": ("TITLE", "TIT2", "©nam"),
    "ARTIST": ("ARTIST", "TPE1", "©ART"),
    "ALBUMARTIST": ("ALBUMARTIST", "TPE2", "aART"),
    "ALBUM": ("ALBUM", "TALB", "©alb"),
    "COMPOSER": ("COMPOSER", "TCOM", "©wrt"),
    "CONDUCTOR": ("CONDUCTOR", "TPE3", "----:com.apple.iTunes:CONDUCTOR"),
    "PRODUCER": ("PRODUCER", "TXXX:PRODUCER", "----:com.apple.iTunes:PRODUCER"),
    "ENGINEER": ("ENGINEER", "TXXX:ENGINEER", "----:com.apple.iTunes:ENGINEER"),
    "ARRANGER": ("ARRANGER", "TXXX:ARRANGER", "----:com.apple.iTunes:ARRANGER"),
    "DATE": ("DATE", "TDRC", "©day"),
    "ORIGINALDATE": ("ORIGINALDATE", "TDOR", "----:com.apple.iTunes:ORIGINALDATE"),
    "ORIGINALYEAR": ("ORIGINALYEAR", "TXXX:ORIGINALYEAR", "----:com.apple.iTunes:ORIGINALYEAR"),
    "RECORDINGDATE": ("RECORDINGDATE", "TXXX:RECORDINGDATE", "----:com.apple.iTunes:RECORDINGDATE"),
    "RECORDINGLOCATION": ("RECORDINGLOCATION", "TXXX:RECORDINGLOCATION", "----:com.apple.iTunes:RECORDINGLOCATION"),
    "LIVE": ("LIVE", "TXXX:LIVE", "----:com.apple.iTunes:LIVE"),
    "DISCSUBTITLE": ("DISCSUBTITLE", "TXXX:DISCSUBTITLE", "----:com.apple.iTunes:DISCSUBTITLE"),
    "TRACKNUMBER": ("TRACKNUMBER", "TRCK", "trkn"),
    "DISCNUMBER": ("DISCNUMBER", "TPOS", "disk"),
    "GENRE": ("GENRE", "TCON", "©gen"),
    "STYLE": ("STYLE", "TXXX:STYLE", "----:com.apple.iTunes:STYLE"),
    "LABEL": ("LABEL", "TPUB", "----:com.apple.iTunes:LABEL"),
    "CATALOGNUMBER": ("CATALOGNUMBER", "TXXX:CATALOGNUMBER", "----:com.apple.iTunes:CATALOGNUMBER"),
    "BARCODE": ("BARCODE", "TXXX:BARCODE", "----:com.apple.iTunes:BARCODE"),
    "ISRC": ("ISRC", "TSRC", "----:com.apple.iTunes:ISRC"),
    "MEDIA": ("MEDIA", "TMED", "----:com.apple.iTunes:MEDIA"),
    "COUNTRY": ("COUNTRY", "TXXX:COUNTRY", "----:com.apple.iTunes:COUNTRY"),
    "RELEASECOUNTRY": ("RELEASECOUNTRY", "TXXX:MusicBrainz Album Release Country", "----:com.apple.iTunes:MusicBrainz Album Release Country"),
    "RELEASETYPE": ("RELEASETYPE", "TXXX:MusicBrainz Album Type", "----:com.apple.iTunes:MusicBrainz Album Type"),
    "RELEASESTATUS": ("RELEASESTATUS", "TXXX:MusicBrainz Album Status", "----:com.apple.iTunes:MusicBrainz Album Status"),
    "SCRIPT": ("SCRIPT", "TXXX:SCRIPT", "----:com.apple.iTunes:SCRIPT"),
    "COPYRIGHT": ("COPYRIGHT", "TCOP", "cprt"),
    "URL": ("URL", "WXXX:URL", "----:com.apple.iTunes:URL"),
    "ASIN": ("ASIN", "TXXX:ASIN", "----:com.apple.iTunes:ASIN"),
    "ARTISTS": ("ARTISTS", "TXXX:ARTISTS", "----:com.apple.iTunes:ARTISTS"),
    "MUSICIANCREDITS": ("MUSICIANCREDITS", "TMCL", "----:com.apple.iTunes:MUSICIANCREDITS"),
    # Dual-compatible classical schema (Roon WORK/SECTION/PART + Apple/Picard MOVEMENTNAME/NUMBER/TOTAL + GROUPING)
    "WORK": ("WORK", "TXXX:WORK", "©wrk"),
    "SECTION": ("SECTION", "TXXX:SECTION", "----:com.apple.iTunes:SECTION"),
    "PART": ("PART", "TXXX:PART", "----:com.apple.iTunes:PART"),
    "MOVEMENTNAME": ("MOVEMENTNAME", "MVNM", "©mvn"),
    "MOVEMENTNUMBER": ("MOVEMENTNUMBER", "MVIN", "©mvi"),
    "MOVEMENTTOTAL": ("MOVEMENTTOTAL", "MVIN", "©mvc"),
    "GROUPING": ("GROUPING", "GRP1", "©grp"),
    # Sort tags
    "TITLESORT": ("TITLESORT", "TSOT", "sonm"),
    "ALBUMSORT": ("ALBUMSORT", "TSOA", "soal"),
    "ARTISTSORT": ("ARTISTSORT", "TSOP", "soar"),
    "ALBUMARTISTSORT": ("ALBUMARTISTSORT", "TSO2", "soaa"),
    # External catalog identifiers
    "MUSICBRAINZ_ALBUMID": ("MUSICBRAINZ_ALBUMID", "TXXX:MusicBrainz Album Id", "----:com.apple.iTunes:MusicBrainz Album Id"),
    "MUSICBRAINZ_TRACKID": ("MUSICBRAINZ_TRACKID", "UFID:http://musicbrainz.org", "----:com.apple.iTunes:MusicBrainz Track Id"),
    "MUSICBRAINZ_RELEASETRACKID": ("MUSICBRAINZ_RELEASETRACKID", "TXXX:MusicBrainz Release Track Id", "----:com.apple.iTunes:MusicBrainz Release Track Id"),
    "MUSICBRAINZ_RELEASEGROUPID": ("MUSICBRAINZ_RELEASEGROUPID", "TXXX:MusicBrainz Release Group Id", "----:com.apple.iTunes:MusicBrainz Release Group Id"),
    "MUSICBRAINZ_ARTISTID": ("MUSICBRAINZ_ARTISTID", "TXXX:MusicBrainz Artist Id", "----:com.apple.iTunes:MusicBrainz Artist Id"),
    "MUSICBRAINZ_ALBUMARTISTID": ("MUSICBRAINZ_ALBUMARTISTID", "TXXX:MusicBrainz Album Artist Id", "----:com.apple.iTunes:MusicBrainz Album Artist Id"),
    "DISCOGS_RELEASE_ID": ("DISCOGS_RELEASE_ID", "TXXX:DISCOGS_RELEASE_ID", "----:com.apple.iTunes:DISCOGS_RELEASE_ID"),
    "ACOUSTID_ID": ("ACOUSTID_ID", "TXXX:Acoustid Id", "----:com.apple.iTunes:Acoustid Id"),
    "ITUNES_CDDB_1": ("ITUNES_CDDB_1", "TXXX:ITUNES_CDDB_1", "----:com.apple.iTunes:ITUNES_CDDB_1"),
    "ITUNES_CDDB_TRACKNUMBER": ("ITUNES_CDDB_TRACKNUMBER", "TXXX:ITUNES_CDDB_TRACKNUMBER", "----:com.apple.iTunes:ITUNES_CDDB_TRACKNUMBER"),
}


def classify_file_rollout(audio_format: str | None, codec: str | None) -> tuple[str, str]:
    """Return (rollout_phase, target_container) under Item 5B."""
    fmt = (audio_format or "").upper()
    cod = (codec or "").upper()
    if fmt == "FLAC":
        return "phase1_flac", "vorbis_utf8"
    if fmt == "MP4" and "ALAC" in cod:
        return "phase2_alac_to_flac", "vorbis_after_alac_rewrap"
    if fmt == "DSF":
        return "phase2_dsf_id3v24", "id3v2.4_utf8"
    if fmt == "MP4":
        return "phase2_m4a_aac", "mp4_atoms"
    return "phase2_other", "id3v2.4_utf8"


def resolve_target_field(tag_key: str, target_container: str) -> str:
    """Resolve canonical tag_key to exact Vorbis / ID3v2.4 UTF-8 / MP4 atom target."""
    k = tag_key.upper()
    v_key, id3_frame, mp4_atom = TAG_FORMAT_MAPPINGS.get(
        k, (k, f"TXXX:{k}", f"----:com.apple.iTunes:{k}")
    )
    if target_container in ("vorbis_utf8", "vorbis_after_alac_rewrap"):
        return v_key
    if target_container == "id3v2.4_utf8":
        return id3_frame
    return mp4_atom


def clean_foreign_utf8_value(val: str | None, normalized_key: str, extra_json: str | None) -> str | None:
    """Guarantee clean UTF-8 (NFC) promotion from foreign FLAC tags, including CP950/Big5 -> UTF-8."""
    if not val:
        return None
    s = val.strip()
    if not s or s.lower() in GARBAGE_VALUES:
        return None
    ex = extra_json or ""
    # Clean Latin-1 '?' mangled Discogs WXXX URLs while preserving exact release/master ID
    if normalized_key == "url" and "discogs.com/" in s.lower() and "?" in s:
        m_u = DISCOGS_URL_ID_RE.search(s)
        if m_u:
            s = f"https://www.discogs.com/{m_u.group(1)}/{m_u.group(2)}"
    # Reject lossy RIFF INFO placeholders or Unicode replacement chars
    if "\ufffd" in s or "???" in s:
        return None
    # CP950/Big5 -> UTF-8 cleanup: normalize fullwidth Big5 Latin sort keys & tortoise brackets to clean ASCII/UTF-8
    has_fullwidth = any("\uff01" <= ch <= "\uff5e" or ch == "\u3000" for ch in s)
    if "cp950" in ex and (normalized_key in ("titlesort", "albumsort", "artistsort", "albumartistsort") or has_fullwidth):
        s = unicodedata.normalize("NFKC", s)
        if not CJK_KANA_RE.search(s):
            s = s.replace("〔", "[").replace("〕", "]").replace("’", "'")
        s = " ".join(s.split())
    # Clean Discogs bilingual duplicate 'X = X' (e.g. '陳明章 = 陳明章' -> '陳明章')
    # and strip Discogs ' = English' suffix on East Asian titles (e.g. '聽故事的人 - 映像音樂輯 = Cinema Music Collection')
    if " = " in s and normalized_key in ("artist", "albumartist", "composer", "album", "albumsort", "title"):
        eq_parts = [p.strip() for p in s.split(" = ") if p.strip()]
        if eq_parts and len(set(eq_parts)) == 1:
            s = eq_parts[0]
        elif normalized_key in ("album", "albumsort", "title") and len(eq_parts) >= 2:
            if CJK_KANA_RE.search(eq_parts[0]) and not CJK_KANA_RE.search(" ".join(eq_parts[1:])):
                s = eq_parts[0]
    # Canonical UTF-8 NFC + Unicode/whitespace hygiene for native FLAC Vorbis comments
    s = clean_unicode_text(s)
    if not s:
        return None
    s = s.encode("utf-8", errors="strict").decode("utf-8", errors="strict")
    return s or None


def strip_accents_lower(s: str | None) -> str:
    if not s:
        return ""
    s = s.lower().replace("ø", "o").replace("ł", "l").replace("æ", "ae").replace("ß", "ss").replace("đ", "d")
    s = unicodedata.normalize("NFKD", s)
    s = "".join(ch for ch in s if not unicodedata.combining(ch))
    s = re.sub(r"[^a-z0-9\u4e00-\u9fff\u3040-\u30ff]+", " ", s)
    return " ".join(s.split())


def is_dead_composer(name: str) -> str | None:
    """Return canonical composer name if `name` is a known non-performing classical composer."""
    key = strip_accents_lower(name)
    if not key or key in PERFORMING_COMPOSERS:
        return None
    if key in DEAD_CLASSICAL_COMPOSERS:
        return ALL_CLASSICAL_COMPOSERS.get(key, DEAD_CLASSICAL_COMPOSERS[key])
    return None


def canonicalize_composer_token(name: str | None) -> str | None:
    """Clean whitespace/NBSP, reject garbage, and map known composer spelling variants to one canonical name."""
    if not name:
        return None
    clean = " ".join(str(name).replace("\xa0", " ").split()).strip()
    if not clean or clean.lower() in GARBAGE_VALUES:
        return None
    key = strip_accents_lower(clean)
    if key in ALL_CLASSICAL_COMPOSERS:
        return ALL_CLASSICAL_COMPOSERS[key]
    return clean


def scan_composers_in_text(text: str, lookup: dict[str, str], min_key_len: int = 5) -> list[str]:
    """Find classical composer names in text longest-key-first, blanking matched spans so full names don't collide with bare surnames."""
    if not text:
        return []
    cleaned = CONDUCTOR_FALSE_COMPOSER_RE.sub(" ", text)
    norm_probe = strip_accents_lower(cleaned)
    found: list[str] = []
    for k, canon in sorted(lookup.items(), key=lambda x: -len(x[0])):
        if len(k) < min_key_len:
            continue
        pat = re.compile(rf"\b{re.escape(k)}\b")
        if pat.search(norm_probe):
            if canon not in found:
                found.append(canon)
            # Blank out matched span so e.g. 'johann strauss ii' never also triggers 'strauss' -> 'Richard Strauss'
            norm_probe = pat.sub(" ", norm_probe)
    return found


def parse_year(val: str | None) -> int | None:
    if not val:
        return None
    m = re.search(r"\b(19\d{2}|20\d{2})\b", str(val))
    return int(m.group(1)) if m else None


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


# ---------- Schema for linked proposed_enrichment.db ----------

STAGING_SCHEMA_SQL = """
PRAGMA foreign_keys = ON;
PRAGMA journal_mode = WAL;
PRAGMA synchronous = NORMAL;

CREATE TABLE source_db_metadata (
    id                  INTEGER PRIMARY KEY CHECK (id = 1),
    source_db_path      TEXT NOT NULL,
    source_db_sha256    TEXT NOT NULL,
    music_root_dir      TEXT NOT NULL,
    source_scan_run_id  INTEGER,
    generated_at        TEXT NOT NULL,
    policy_rules_json   TEXT NOT NULL
);

CREATE TABLE proposed_albums (
    id                          INTEGER PRIMARY KEY AUTOINCREMENT,
    source_album_id             INTEGER NOT NULL UNIQUE,
    dir_path                    TEXT NOT NULL UNIQUE,
    track_count                 INTEGER NOT NULL,
    formats                     TEXT,
    rollout_phase               TEXT NOT NULL DEFAULT 'phase1_flac',
    tag_origin                  TEXT,
    primary_genre_category      TEXT,
    classical_epoch             TEXT,
    enrichment_gate             TEXT,
    adjudicated_source          TEXT,
    adjudicated_confidence      REAL,
    auto_enrich_safe_prob       REAL,
    local_tag_quality_score     REAL,
    review_priority             TEXT NOT NULL,
    review_status               TEXT NOT NULL DEFAULT 'pending_review',
    reviewer_notes              TEXT,
    issues_json                 TEXT NOT NULL DEFAULT '[]',
    -- Side-by-side Album-Level Local vs Proposed fields (avoids SQL reserved keyword CURRENT_DATE!)
    local_album                 TEXT,
    proposed_album              TEXT,
    local_albumartist           TEXT,
    proposed_albumartist        TEXT,
    local_composer              TEXT,
    proposed_composer           TEXT,
    local_date                  TEXT,
    proposed_date               TEXT,
    date_rule_note              TEXT,
    local_originaldate          TEXT,
    proposed_originaldate       TEXT,
    originaldate_rule_note      TEXT,
    local_label                 TEXT,
    proposed_label              TEXT,
    local_catno                 TEXT,
    proposed_catno              TEXT,
    local_barcode               TEXT,
    proposed_barcode            TEXT,
    local_genre                 TEXT,
    proposed_genre              TEXT,
    local_mb_albumid            TEXT,
    proposed_mb_albumid         TEXT,
    local_discogs_url           TEXT,
    proposed_discogs_url        TEXT,
    roon_title                  TEXT,
    roon_artist                 TEXT,
    roon_track_count            INTEGER,
    roon_same_release_prob      REAL,
    proposed_tag_change_count   INTEGER NOT NULL DEFAULT 0,
    proposed_artwork_count      INTEGER NOT NULL DEFAULT 0,
    classical_work_issue_count  INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE proposed_file_tags (
    id                  INTEGER PRIMARY KEY AUTOINCREMENT,
    source_file_id      INTEGER NOT NULL,
    source_album_id     INTEGER NOT NULL,
    rel_path            TEXT NOT NULL,
    abs_path            TEXT NOT NULL,
    file_size           INTEGER NOT NULL,
    mtime_ns            INTEGER NOT NULL,
    audio_format        TEXT NOT NULL,
    rollout_phase       TEXT NOT NULL,
    target_container    TEXT NOT NULL,
    target_field        TEXT NOT NULL,
    tag_key             TEXT NOT NULL,
    action              TEXT NOT NULL,
    current_value       TEXT,
    proposed_value      TEXT,
    change_reason       TEXT NOT NULL,
    source_provenance   TEXT NOT NULL,
    confidence          REAL,
    requires_review     INTEGER NOT NULL DEFAULT 1,
    review_decision     TEXT NOT NULL DEFAULT 'pending',
    reviewer_override   TEXT,
    UNIQUE(source_file_id, tag_key)
);

CREATE TABLE tag_format_mapping (
    canonical_key       TEXT PRIMARY KEY,
    vorbis_key          TEXT NOT NULL,
    id3v24_utf8_frame   TEXT NOT NULL,
    mp4_atom            TEXT NOT NULL
);

CREATE TABLE proposed_alac_to_flac_conversions (
    id                  INTEGER PRIMARY KEY AUTOINCREMENT,
    source_file_id      INTEGER NOT NULL UNIQUE,
    source_album_id     INTEGER NOT NULL,
    rel_path            TEXT NOT NULL,
    abs_path            TEXT NOT NULL,
    file_size           INTEGER NOT NULL,
    mtime_ns            INTEGER NOT NULL,
    codec               TEXT NOT NULL,
    sample_rate         INTEGER,
    bits_per_sample     INTEGER,
    target_rel_path     TEXT NOT NULL,
    verification_rule   TEXT NOT NULL DEFAULT 'decoded_pcm_md5_must_match_bit_exact',
    action              TEXT NOT NULL DEFAULT 'rewrap_alac_to_flac_lossless',
    review_decision     TEXT NOT NULL DEFAULT 'pending'
);

CREATE TABLE proposed_artwork_promotions (
    id                  INTEGER PRIMARY KEY AUTOINCREMENT,
    source_file_id      INTEGER NOT NULL,
    source_album_id     INTEGER NOT NULL,
    rel_path            TEXT NOT NULL,
    file_size           INTEGER NOT NULL,
    mtime_ns            INTEGER NOT NULL,
    foreign_source      TEXT NOT NULL,
    mime_type           TEXT,
    picture_type_name   TEXT,
    width               INTEGER,
    height              INTEGER,
    byte_size           INTEGER NOT NULL,
    sha256              TEXT NOT NULL,
    action              TEXT NOT NULL DEFAULT 'promote_to_flac_picture',
    review_decision     TEXT NOT NULL DEFAULT 'pending'
);

CREATE TABLE proposed_foreign_block_strips (
    id                  INTEGER PRIMARY KEY AUTOINCREMENT,
    source_file_id      INTEGER NOT NULL UNIQUE,
    source_album_id     INTEGER NOT NULL,
    rel_path            TEXT NOT NULL,
    abs_path            TEXT NOT NULL,
    file_size           INTEGER NOT NULL,
    mtime_ns            INTEGER NOT NULL,
    mode                TEXT NOT NULL,
    app_ids_json        TEXT NOT NULL,
    block_count         INTEGER NOT NULL,
    reclaimable_bytes   INTEGER NOT NULL,
    prerequisite        TEXT NOT NULL,
    action              TEXT NOT NULL DEFAULT 'strip_foreign_application_blocks',
    review_decision     TEXT NOT NULL DEFAULT 'pending'
);

CREATE TABLE foreign_flac_profile (
    id                      INTEGER PRIMARY KEY AUTOINCREMENT,
    source_album_id         INTEGER NOT NULL UNIQUE,
    dir_path                TEXT NOT NULL UNIQUE,
    mode                    TEXT NOT NULL,
    bucket                  TEXT NOT NULL,
    flac_file_count         INTEGER NOT NULL,
    containers_json         TEXT NOT NULL,
    native_tag_rows         INTEGER NOT NULL,
    foreign_tag_rows        INTEGER NOT NULL,
    foreign_picture_count   INTEGER NOT NULL,
    cp950_tag_rows          INTEGER NOT NULL DEFAULT 0,
    cp1252_tag_rows         INTEGER NOT NULL DEFAULT 0,
    riff_info_mojibake_rows INTEGER NOT NULL DEFAULT 0,
    wxxx_qmark_url_rows     INTEGER NOT NULL DEFAULT 0,
    strip_block_count       INTEGER NOT NULL DEFAULT 0,
    reclaimable_bytes       INTEGER NOT NULL DEFAULT 0,
    foreign_keys_json       TEXT NOT NULL,
    native_only_keys_json   TEXT NOT NULL DEFAULT '[]',
    foreign_only_keys_json  TEXT NOT NULL DEFAULT '[]',
    promotion_strategy      TEXT NOT NULL,
    sample_issues           TEXT
);

CREATE TABLE classical_work_part_issues (
    id                          INTEGER PRIMARY KEY AUTOINCREMENT,
    source_file_id              INTEGER NOT NULL UNIQUE,
    source_album_id             INTEGER NOT NULL,
    dir_path                    TEXT NOT NULL,
    rel_path                    TEXT NOT NULL,
    filename                    TEXT NOT NULL,
    classical_epoch             TEXT,
    current_title               TEXT,
    current_composer            TEXT,
    current_work                TEXT,
    current_section             TEXT,
    current_part                TEXT,
    current_grouping            TEXT,
    current_subtitle            TEXT,
    title_pattern               TEXT NOT NULL,
    issue_flags_json            TEXT NOT NULL,
    severity                    TEXT NOT NULL,
    proposed_work               TEXT,
    proposed_work_catalog_id    TEXT,
    proposed_section            TEXT,
    proposed_part               TEXT,
    proposed_movement_number    INTEGER,
    proposed_movement_total     INTEGER,
    proposed_movement_name      TEXT,
    proposed_grouping           TEXT,
    proposed_clean_title        TEXT,
    roon_clean_title            TEXT,
    roon_work                   TEXT,
    roon_movement               TEXT,
    roon_credits                TEXT,
    parse_confidence            TEXT NOT NULL,
    review_decision             TEXT NOT NULL DEFAULT 'pending',
    reviewer_notes              TEXT
);

CREATE TABLE classical_work_part_album_summary (
    source_album_id             INTEGER PRIMARY KEY,
    dir_path                    TEXT NOT NULL UNIQUE,
    classical_epoch             TEXT,
    track_count                 INTEGER NOT NULL,
    tracks_with_existing_work   INTEGER NOT NULL,
    tracks_with_issues          INTEGER NOT NULL,
    distinct_proposed_works     INTEGER NOT NULL,
    bare_movement_tracks        INTEGER NOT NULL,
    composer_prefix_tracks      INTEGER NOT NULL,
    monolithic_tracks           INTEGER NOT NULL,
    three_level_tracks          INTEGER NOT NULL,
    inverted_bracket_tracks     INTEGER NOT NULL,
    untagged_tracks             INTEGER NOT NULL,
    missing_composer_tracks     INTEGER NOT NULL,
    numbering_styles            TEXT,
    inconsistent_numbering      INTEGER NOT NULL DEFAULT 0,
    primary_recommendation      TEXT NOT NULL
);

CREATE INDEX idx_prop_albums_priority ON proposed_albums(review_priority, review_status);
CREATE INDEX idx_prop_albums_gate ON proposed_albums(enrichment_gate);
CREATE INDEX idx_prop_tags_file ON proposed_file_tags(source_file_id);
CREATE INDEX idx_prop_tags_album ON proposed_file_tags(source_album_id);
CREATE INDEX idx_prop_tags_key_action ON proposed_file_tags(tag_key, action);
CREATE INDEX idx_prop_tags_review ON proposed_file_tags(requires_review, review_decision);
CREATE INDEX idx_prop_art_album ON proposed_artwork_promotions(source_album_id);
CREATE INDEX idx_prop_fstrip_album ON proposed_foreign_block_strips(source_album_id);
CREATE INDEX idx_prop_alac_album ON proposed_alac_to_flac_conversions(source_album_id);
CREATE INDEX idx_prop_tags_phase ON proposed_file_tags(rollout_phase, target_container);
CREATE INDEX idx_classical_wp_album ON classical_work_part_issues(source_album_id);
CREATE INDEX idx_classical_wp_pattern ON classical_work_part_issues(title_pattern, severity);

CREATE VIEW v_review_queue_albums AS
SELECT
    review_priority,
    review_status,
    enrichment_gate,
    dir_path,
    track_count,
    formats,
    tag_origin,
    primary_genre_category,
    adjudicated_source,
    ROUND(auto_enrich_safe_prob, 2) AS safe_p,
    ROUND(local_tag_quality_score, 2) AS quality_0_4,
    proposed_tag_change_count,
    proposed_artwork_count,
    classical_work_issue_count,
    issues_json
FROM proposed_albums
ORDER BY
    CASE review_priority WHEN 'P0_critical' THEN 0 WHEN 'P1_high' THEN 1 WHEN 'P2_medium' THEN 2 ELSE 3 END,
    proposed_tag_change_count DESC,
    dir_path;

CREATE VIEW v_review_date_changes AS
SELECT
    dir_path,
    enrichment_gate,
    adjudicated_source,
    local_date,
    proposed_date,
    date_rule_note,
    local_originaldate,
    proposed_originaldate,
    originaldate_rule_note,
    review_status
FROM proposed_albums
WHERE COALESCE(local_date, '') != COALESCE(proposed_date, '')
   OR COALESCE(local_originaldate, '') != COALESCE(proposed_originaldate, '')
ORDER BY
    CASE WHEN local_date IS NOT NULL AND proposed_date IS NOT NULL AND local_date != proposed_date THEN 0 ELSE 1 END,
    dir_path;

CREATE VIEW v_review_artist_composer_fixes AS
SELECT
    dir_path,
    primary_genre_category,
    local_albumartist,
    proposed_albumartist,
    local_composer,
    proposed_composer,
    review_status,
    issues_json
FROM proposed_albums
WHERE COALESCE(local_albumartist, '') != COALESCE(proposed_albumartist, '')
   OR COALESCE(local_composer, '') != COALESCE(proposed_composer, '')
   OR issues_json LIKE '%swapped_composer_artist%'
ORDER BY dir_path;

CREATE VIEW v_review_foreign_flac_promotions AS
SELECT
    mode,
    bucket,
    dir_path,
    flac_file_count,
    foreign_tag_rows,
    native_tag_rows,
    foreign_picture_count,
    cp950_tag_rows,
    cp1252_tag_rows,
    riff_info_mojibake_rows,
    wxxx_qmark_url_rows,
    strip_block_count,
    ROUND(reclaimable_bytes / 1048576.0, 2) AS reclaimable_mb,
    promotion_strategy,
    sample_issues
FROM foreign_flac_profile
ORDER BY mode, bucket, dir_path;

CREATE VIEW v_review_classical_work_part AS
SELECT
    s.dir_path,
    s.classical_epoch,
    s.track_count,
    s.tracks_with_existing_work,
    s.tracks_with_issues,
    s.distinct_proposed_works,
    s.bare_movement_tracks,
    s.composer_prefix_tracks,
    s.monolithic_tracks,
    s.three_level_tracks,
    s.inverted_bracket_tracks,
    s.inconsistent_numbering,
    s.missing_composer_tracks,
    s.primary_recommendation
FROM classical_work_part_album_summary s
ORDER BY s.tracks_with_issues DESC, s.bare_movement_tracks DESC, s.dir_path;

CREATE VIEW v_review_tag_diff_summary AS
SELECT
    tag_key,
    action,
    COUNT(*) AS proposed_rows,
    COUNT(DISTINCT source_album_id) AS affected_albums,
    SUM(requires_review) AS needs_human_review
FROM proposed_file_tags
GROUP BY tag_key, action
ORDER BY proposed_rows DESC;

CREATE VIEW v_review_roon_comparison AS
SELECT
    dir_path,
    primary_genre_category,
    track_count AS local_tracks,
    roon_track_count,
    ROUND(roon_same_release_prob, 2) AS roon_confirm_p,
    local_album,
    roon_title,
    proposed_album,
    local_albumartist,
    roon_artist,
    proposed_albumartist,
    enrichment_gate,
    review_priority,
    review_status
FROM proposed_albums
ORDER BY CASE WHEN roon_title IS NULL THEN 1 ELSE 0 END, dir_path;

CREATE VIEW v_review_format_rollout AS
SELECT
    t.rollout_phase,
    t.audio_format,
    t.target_container,
    COUNT(DISTINCT t.source_album_id) AS albums,
    COUNT(DISTINCT t.source_file_id) AS files,
    COUNT(*) AS staged_tag_rows,
    SUM(CASE WHEN t.review_decision = 'approved' THEN 1 ELSE 0 END) AS approved_rows
FROM proposed_file_tags t
GROUP BY t.rollout_phase, t.audio_format, t.target_container
ORDER BY t.rollout_phase, t.audio_format;
"""


# ---------- Helper: extract earliest first-release date from reconcile_cache.db ----------

def _has_table(conn: sqlite3.Connection, table_name: str) -> bool:
    """Return True if `table_name` exists in SQLite `conn`."""
    return (
        conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?",
            (table_name,),
        ).fetchone()
        is not None
    )


_GEMINI_OPTIONAL_COLS: tuple[str, ...] = (
    "best_catalog_choice",
    "best_catalog_confidence",
    "auto_enrich_safe_prob",
    "primary_genre_category",
    "classical_epoch",
    "is_compilation_prob",
    "is_live_recording_prob",
    "swapped_composer_prob",
    "tag_conflict_noise_prob",
    "canonical_date_source",
    "local_tag_quality_score",
    "mb_same_release_prob",
    "discogs_same_release_prob",
    "deezer_same_release_prob",
    "itunes_same_release_prob",
    "acoustid_same_release_prob",
    "roon_same_release_prob",
)


def _is_heuristic_credible(match: dict[str, Any] | None) -> bool:
    """Return True if an unadjudicated catalog match is strong enough to stage for human review."""
    if not match:
        return False
    tier = (match.get("confidence_tier") or "").strip().lower()
    if tier in ("exact_id", "high"):
        return True
    try:
        return float(match.get("confidence_score") or 0.0) >= 0.85
    except (TypeError, ValueError):
        return False


def _infer_is_classical_heuristic(
    alb: dict[str, Any],
    trusted_m: dict[str, Any] | None,
) -> bool:
    """Infer whether an unadjudicated album is classical from local/catalog genres or known composers."""
    for raw_genre in (
        alb.get("local_genre"),
        trusted_m.get("remote_genre") if trusted_m else None,
    ):
        g = normalize_genre(raw_genre)
        if g and "classical" in g.casefold():
            return True
    for raw_field in (
        alb.get("local_composer"),
        alb.get("local_albumartist"),
        alb.get("local_artist"),
    ):
        if not raw_field:
            continue
        for token in re.split(r"[;/,\n]+", str(raw_field)):
            if is_dead_composer(token):
                return True
    return False


def _resolve_album_match_context(
    alb: dict[str, Any],
    matches: dict[str, dict[str, Any]],
    has_gemini_tbl: bool,
) -> dict[str, Any]:
    """Resolve gate, trusted catalog matches, and classical flag with optional Gemini adjudication."""
    if has_gemini_tbl:
        adj_src = alb["best_catalog_choice"]
        safe_p = alb["auto_enrich_safe_prob"]
        if safe_p is not None and safe_p >= 0.85 and adj_src and adj_src != "other":
            gate = "auto_enrich_ready"
        elif safe_p is not None and safe_p >= 0.55 and adj_src and adj_src != "other":
            gate = "needs_review"
        else:
            gate = "manual_or_unmatched"

        trusted_m = None
        if adj_src and adj_src != "other" and adj_src in matches:
            trusted_m = matches[adj_src]
        else:
            for cand_s, prob_col in (
                ("acoustid", "acoustid_same_release_prob"),
                ("musicbrainz", "mb_same_release_prob"),
                ("discogs", "discogs_same_release_prob"),
                ("deezer", "deezer_same_release_prob"),
                ("itunes", "itunes_same_release_prob"),
            ):
                if cand_s in matches and alb.get(prob_col) is not None and float(alb[prob_col]) >= 0.70:
                    trusted_m = matches[cand_s]
                    break

        mb_m = matches.get("musicbrainz") if (alb.get("mb_same_release_prob") or 0) >= 0.70 else None
        dc_m = matches.get("discogs") if (alb.get("discogs_same_release_prob") or 0) >= 0.70 else None
        ac_m = matches.get("acoustid") if (alb.get("acoustid_same_release_prob") or 0) >= 0.70 else None
        it_m = matches.get("itunes") if (alb.get("itunes_same_release_prob") or 0) >= 0.70 else None
        dz_m = matches.get("deezer") if (alb.get("deezer_same_release_prob") or 0) >= 0.70 else None
        if mb_m is None and ac_m is not None:
            mb_m = ac_m
        roon_m = matches.get("roon")
        roon_confirmed = roon_m is not None and (alb.get("roon_same_release_prob") or 0) >= 0.70
        is_classical = alb["primary_genre_category"] == "classical"
        return {
            "adj_src": adj_src,
            "safe_p": safe_p,
            "gate": gate,
            "trusted_m": trusted_m,
            "mb_m": mb_m,
            "dc_m": dc_m,
            "ac_m": ac_m,
            "it_m": it_m,
            "dz_m": dz_m,
            "roon_m": roon_m,
            "roon_confirmed": roon_confirmed,
            "is_classical": is_classical,
        }

    # Heuristic fallback when `gemini_adjudications` is absent (zero-API / offline mode):
    # Never auto-approve (`auto_enrich_ready`); stage credible matches under `needs_review`.
    mb_m = matches.get("musicbrainz") if _is_heuristic_credible(matches.get("musicbrainz")) else None
    dc_m = matches.get("discogs") if _is_heuristic_credible(matches.get("discogs")) else None
    ac_m = matches.get("acoustid") if _is_heuristic_credible(matches.get("acoustid")) else None
    it_m = matches.get("itunes") if _is_heuristic_credible(matches.get("itunes")) else None
    dz_m = matches.get("deezer") if _is_heuristic_credible(matches.get("deezer")) else None
    if mb_m is None and ac_m is not None:
        mb_m = ac_m
    roon_m = matches.get("roon")
    roon_confirmed = _is_heuristic_credible(roon_m)

    trusted_m = None
    best_src = alb.get("best_source")
    if best_src and best_src in matches and _is_heuristic_credible(matches[best_src]):
        trusted_m = matches[best_src]
    else:
        for cand_m in (ac_m, mb_m, dc_m, dz_m, it_m):
            if cand_m is not None:
                trusted_m = cand_m
                break

    gate = "needs_review" if (trusted_m is not None or roon_confirmed) else "manual_or_unmatched"
    is_classical = _infer_is_classical_heuristic(alb, trusted_m)
    return {
        "adj_src": None,
        "safe_p": None,
        "gate": gate,
        "trusted_m": trusted_m,
        "mb_m": mb_m,
        "dc_m": dc_m,
        "ac_m": ac_m,
        "it_m": it_m,
        "dz_m": dz_m,
        "roon_m": roon_m,
        "roon_confirmed": roon_confirmed,
        "is_classical": is_classical,
    }


def load_cached_first_release_dates(cache_path: Path) -> dict[str, str]:
    """Read MusicBrainz release-group first-release-date from reconcile_cache.db without HTTP."""
    out: dict[str, str] = {}
    if not cache_path.exists():
        return out
    cc = sqlite3.connect(f"file:{cache_path}?mode=ro", uri=True, timeout=30)
    try:
        if not _has_table(cc, "http_cache"):
            return out
        for (url, body) in cc.execute(
            "SELECT url, body FROM http_cache WHERE status = 200 AND url LIKE 'https://musicbrainz.org/ws/2/release/%' AND url LIKE '%release-groups%'"
        ):
            if not body:
                continue
            try:
                data = json.loads(body)
            except Exception:
                continue
            rid = data.get("id")
            rg = data.get("release-group") or {}
            frd = rg.get("first-release-date")
            if rid and frd:
                out[rid] = frd
    finally:
        cc.close()
    return out


# ---------- Rule 3: Clean Performer vs Composer separation ----------

def split_multiline_role_artist(raw: str | None) -> tuple[list[str], list[str], list[str], list[str]]:
    """Parse multi-line Qobuz artist strings into (performers, composers, conductors, labels)."""
    performers: list[str] = []
    composers: list[str] = []
    conductors: list[str] = []
    labels: list[str] = []
    if not raw:
        return performers, composers, conductors, labels

    lines = [ln.strip() for ln in re.split(r"[\r\n]+", raw) if ln.strip()]
    if len(lines) == 1 and not re.search(r",\s*(MainArtist|Composer|Conductor|MusicPublisher|Lyricist)\b", lines[0], re.I):
        return [], [], [], []

    for ln in lines:
        m = re.match(r"^(.+?),\s*(MainArtist|Composer|Conductor|MusicPublisher|Author|Lyricist|Performer|Artist|Violin|Piano|Cello|Oboe|Soprano|Baritone|Tenor|Mezzo-Soprano|Organ.*|Guitar|Clarinet|Flute|Trumpet|Harpsichord|Orchestra|Ensemble|Choir|Chorus|Soloist)$", ln, re.I)
        if m:
            name, role = m.group(1).strip(), m.group(2).strip().lower()
            if "composer" in role:
                composers.append(name)
            elif "musicpublisher" in role:
                labels.append(name)
            elif "conductor" in role:
                conductors.append(name)
                performers.append(name)
            else:
                performers.append(name)
        else:
            # Plain name line without role suffix
            comp = is_dead_composer(ln)
            if comp:
                composers.append(comp)
            else:
                performers.append(ln)
    return (
        list(dict.fromkeys(performers)),
        list(dict.fromkeys(composers)),
        list(dict.fromkeys(conductors)),
        list(dict.fromkeys(labels)),
    )


def separate_performers_and_composers(
    raw_artist: str | None,
    raw_albumartist: str | None,
    raw_composer: str | None,
    local_album: str | None,
    dir_path: str,
    remote_artist: str | None,
    is_classical: bool,
    allow_album_path_inference: bool = True,
) -> dict[str, Any]:
    """Enforce: performers in ARTIST / ALBUMARTIST, composer strictly in COMPOSER."""
    notes: list[str] = []
    found_composers: list[str] = []
    found_conductors: list[str] = []
    found_labels: list[str] = []

    def add_composer(val: str | None) -> None:
        c = canonicalize_composer_token(val)
        if c and c not in found_composers:
            found_composers.append(c)

    # Start with existing valid composer (canonicalizing spelling variants & NBSP)
    if raw_composer and raw_composer.strip().lower() not in GARBAGE_VALUES:
        for part in re.split(r"[;\n]+", raw_composer):
            add_composer(part)
    elif raw_composer and raw_composer.strip().lower() in GARBAGE_VALUES:
        notes.append(f"remove_garbage_composer:{raw_composer.strip()}")

    def clean_entity_list(val: str | None, field_label: str, collect_composers: bool = True) -> list[str]:
        if not val:
            return []
        # 0a. Deduplicate Discogs bilingual duplicate artist 'X = X' (e.g. '陳明章 = 陳明章' -> '陳明章')
        if " = " in val:
            eq_parts = [p.strip() for p in val.split(" = ") if p.strip()]
            if eq_parts and len(set(eq_parts)) == 1:
                val = eq_parts[0]
                notes.append(f"dedup_bilingual_eq_{field_label}")
        # 0. Explicit Chinese composer/arranger format: "楊三郎 作曲 / 黃安倫 編曲"
        m_zh = CHINESE_COMPOSER_ROLE_RE.match(val.strip())
        if m_zh:
            if collect_composers:
                add_composer(m_zh.group(1))
                notes.append(f"extracted_chinese_composer_from_{field_label}:{m_zh.group(1).strip()}")
            return [val.strip()]

        # 1. Check multi-line Qobuz role pollution
        perfs, comps, conds, lbls = split_multiline_role_artist(val)
        if perfs or comps or lbls:
            notes.append(f"split_multiline_roles:{field_label}")
            if collect_composers:
                for c in comps:
                    add_composer(c)
            for cd in conds:
                if cd not in found_conductors:
                    found_conductors.append(cd)
            for lb in lbls:
                if lb not in found_labels:
                    found_labels.append(lb)
            # Filter any dead composers that slipped into performers
            clean_p = []
            for p in perfs:
                dc = is_dead_composer(p)
                if dc:
                    if collect_composers:
                        add_composer(dc)
                else:
                    clean_p.append(p)
            return clean_p

        # 2. Check if the entire field is actually the album title (e.g. Pollini CD36!)
        if local_album and strip_accents_lower(val) == strip_accents_lower(local_album) and len(val) > 14:
            notes.append(f"album_title_in_{field_label}")
            return []

        # 3. Split by ';' or ' , ' (and ' / ' or ' • ' when any part is a dead classical composer!)
        tokens = [t.strip() for t in re.split(r"\s*;\s*|\s+,\s+", val) if t.strip()]
        # Expand ' / ' and ' • ' segments whenever a dead composer is embedded (e.g., [191] 'Johann Sebastian Bach / György Sebök', [192] 'Nikolai Rimsky-Korsakov / Berliner Philharmoniker • Herbert von Karajan')
        expanded_slash: list[str] = []
        for tok in tokens:
            if " / " in tok or "•" in tok:
                sub_parts = [p.strip() for p in re.split(r"\s*/\s*|\s*•\s*", tok) if p.strip()]
                if any(is_dead_composer(re.sub(r"\s*\([^)]*\)\s*", " ", p).strip()) for p in sub_parts):
                    expanded_slash.extend(sub_parts)
                    continue
            expanded_slash.append(tok)
        tokens = expanded_slash
        # If single token with commas, check if leading comma-token is a dead composer (e.g. "Edvard Grieg, Alice Sara Ott, ...")
        if len(tokens) == 1 and "," in tokens[0]:
            comma_parts = [p.strip() for p in tokens[0].split(",") if p.strip()]
            if any(is_dead_composer(p) for p in comma_parts):
                tokens = comma_parts
        # If classical and a token is "Composer A & Composer B" (e.g., "Chen Gang & He Zhanhao", "Johann Strauss II & Josef Strauss")
        if is_classical:
            expanded: list[str] = []
            for tok in tokens:
                if " & " in tok:
                    amp_parts = [p.strip() for p in tok.split("&") if p.strip()]
                    if len(amp_parts) >= 2 and all(is_dead_composer(p) for p in amp_parts):
                        expanded.extend(amp_parts)
                        continue
                expanded.append(tok)
            tokens = expanded

        # Special classical guard: swapped performing composer in track ARTIST (e.g., Pollini CD1 [231]
        # where ALBUMARTIST='Maurizio Pollini', track ARTIST='Igor Stravinsky' or 'Pierre Boulez', COMPOSER=None)
        if (
            is_classical
            and field_label == "artist"
            and len(tokens) == 1
            and not raw_composer
            and raw_albumartist
            and strip_accents_lower(tokens[0]) in ("igor stravinsky", "pierre boulez", "leonard bernstein", "benjamin britten")
            and strip_accents_lower(tokens[0]) not in strip_accents_lower(raw_albumartist)
        ):
            canon_pc = ALL_CLASSICAL_COMPOSERS[strip_accents_lower(tokens[0])]
            notes.append(f"moved_swapped_performing_composer_from_artist:{canon_pc}")
            if collect_composers:
                add_composer(canon_pc)
            return []

        raw_comp_set = {
            canonicalize_composer_token(p)
            for p in re.split(r"[;\n]+", raw_composer or "")
            if canonicalize_composer_token(p)
        }
        clean_p = []
        for tok in tokens:
            # Strip trailing role parens only for dead-composer check
            tok_no_paren = re.sub(r"\s*\([^)]*\)\s*", " ", tok).strip()
            dc = is_dead_composer(tok_no_paren)
            # Also catch "<Dead Composer> transcr./arr./orch. <Performer>" on classical tracks (e.g. [320] T1)
            if not dc and is_classical:
                m_tr = re.match(r"^(.+?)\s+(?:transcr|arr|orch)\.?\s+(.+)$", tok_no_paren, re.I)
                if m_tr:
                    dc_tr = is_dead_composer(m_tr.group(1).strip())
                    if dc_tr:
                        notes.append(f"moved_composer_from_{field_label}:{dc_tr}")
                        if collect_composers:
                            add_composer(dc_tr)
                        continue
            if dc and (is_classical or (len(tokens) >= 2 and dc in raw_comp_set)):
                notes.append(f"moved_composer_from_{field_label}:{dc}")
                if collect_composers:
                    add_composer(dc)
            elif tok.strip().lower() in GARBAGE_VALUES:
                notes.append(f"removed_garbage_from_{field_label}")
            else:
                clean_p.append(tok)
        return list(dict.fromkeys(clean_p))

    clean_artists = clean_entity_list(raw_artist, "artist", collect_composers=True)
    # In per-track mode (allow_album_path_inference=False), NEVER smear albumartist composers onto individual tracks!
    clean_albumartists = clean_entity_list(raw_albumartist, "albumartist", collect_composers=allow_album_path_inference)

    # Infer missing composer on classical albums from title/album/dir_path ONLY at album level
    if allow_album_path_inference and is_classical and not found_composers:
        probe_text = f"{local_album or ''} {dir_path}"
        m_pre = COMPOSER_PREFIX_RE.match(local_album or "")
        if m_pre:
            dc = ALL_CLASSICAL_COMPOSERS.get(strip_accents_lower(m_pre.group(1)))
            if dc:
                add_composer(dc)
                notes.append(f"inferred_composer_from_album_prefix:{dc}")
        if not found_composers:
            for canon in scan_composers_in_text(probe_text, ALL_CLASSICAL_COMPOSERS, min_key_len=5):
                add_composer(canon)
            if found_composers:
                notes.append(f"inferred_composer_from_album_or_path:{'; '.join(found_composers[:3])}")

    # Recover performer if artist/albumartist became empty after stripping dead composer
    def recover_performer() -> list[str]:
        if clean_albumartists and clean_albumartists != ["Various Artists"]:
            return clean_albumartists
        if clean_artists:
            return clean_artists
        # Try parenthetical performer in album title e.g. "Pièces de clavecin (Huguette Dreyfus)"
        m_par = re.search(r"\(([A-ZÀ-Ü][A-Za-zÀ-ÖØ-öø-ÿ\s\.-]{4,40})\)$", local_album or "")
        if m_par and not is_dead_composer(m_par.group(1)):
            notes.append(f"recovered_performer_from_album_parens:{m_par.group(1)}")
            return [m_par.group(1).strip()]
        # Try top folder name (e.g., "Maurizio Pollini – Complete Recordings On DG")
        top = dir_path.split("/")[0]
        top_clean = re.sub(r"\s*[–-]\s*Complete Recordings.*$", "", top).strip()
        if top_clean and not re.match(r"^\d{6,}", top_clean) and top_clean.lower() not in ("various artists", "compilations"):
            parts = [p.strip() for p in re.split(r"[;,]", top_clean) if p.strip() and not is_dead_composer(p)]
            if parts:
                notes.append(f"recovered_performer_from_folder:{'; '.join(parts)}")
                return parts
        # Try reconciled remote_artist (filtering out dead composers!)
        if remote_artist:
            r_parts = [p.strip() for p in re.split(r"[;,]", remote_artist) if p.strip() and not is_dead_composer(p)]
            if r_parts:
                notes.append(f"recovered_performer_from_catalog:{'; '.join(r_parts)}")
                return r_parts
        return []

    if not clean_artists:
        clean_artists = recover_performer()
    if not clean_albumartists:
        clean_albumartists = recover_performer()

    return {
        "proposed_artist": "; ".join(clean_artists) if clean_artists else None,
        "proposed_albumartist": "; ".join(clean_albumartists) if clean_albumartists else None,
        "proposed_composer": "; ".join(found_composers) if found_composers else None,
        "proposed_conductor": "; ".join(found_conductors) if found_conductors else None,
        "extracted_label": "; ".join(found_labels) if found_labels else None,
        "notes": notes,
    }


def resolve_track_composer(
    f: dict[str, Any],
    alb: dict[str, Any],
    f_role: dict[str, Any],
    rtr_f: dict[str, Any] | None,
    rtr_track_aligned: bool,
    tr_rec: dict[str, Any] | None,
    prop_albumartist: str | None,
    album_single_composer_safe: str | None,
    is_classical: bool,
) -> tuple[str | None, str | None, str]:
    """Resolve accurate per-track COMPOSER without smearing multi-composer albums across tracks.

    Returns (composer_value, provenance, reason).
    """
    eff_title = (
        (f.get("title") or "").strip()
        or (tr_rec.get("remote_title") if tr_rec else "")
        or (rtr_f.get("roon_clean_title") if (rtr_track_aligned and rtr_f) else "")
        or ""
    )
    # 0. Non-musical tracks (applause, short speech, announcements) never take a composer!
    if eff_title and NON_MUSICAL_TRACK_RE.search(eff_title):
        return None, None, "non_musical_interlude"

    # 1. Track's own explicit embedded COMPOSER or swapped composer in track ARTIST
    if f_role.get("proposed_composer"):
        return f_role["proposed_composer"], "artist_composer_policy", "Rule 3: per-track composer strictly in COMPOSER"

    if not is_classical:
        return None, None, "non_classical_keep_local"

    fn_stem = os.path.splitext(f.get("filename") or "")[0]
    roon_work = (rtr_f.get("roon_work") or "") if (rtr_track_aligned and rtr_f) else ""
    track_text = " | ".join(x for x in (eff_title, fn_stem, roon_work) if x)
    track_norm = strip_accents_lower(track_text)
    alb_context = f"{alb.get('local_album') or ''} {alb.get('dir_path') or ''}"
    alb_norm = strip_accents_lower(alb_context)

    # 2. Track's own verified Roon credits (exact full-name lookup, excluding arrangers/orchestrators/conductors)
    if rtr_track_aligned and rtr_f and rtr_f.get("roon_credits"):
        excluded_arrangers: set[str] = set()
        for m_arr in ORCH_ARR_CREDIT_RE.finditer(track_text):
            c_arr = canonicalize_composer_token(m_arr.group(1))
            if c_arr:
                excluded_arrangers.add(c_arr)

        aa_norm = strip_accents_lower(prop_albumartist or "")
        rc_found: list[str] = []
        raw_tokens = [tok.strip() for tok in str(rtr_f["roon_credits"]).split(",") if tok.strip()]
        for tok in raw_tokens:
            if CONDUCTOR_FALSE_COMPOSER_RE.search(tok):
                continue
            sub_toks = [tok]
            if " & " in tok:
                amp_parts = [p.strip() for p in tok.split("&") if p.strip()]
                if all(strip_accents_lower(p) in ALL_CLASSICAL_COMPOSERS for p in amp_parts):
                    sub_toks = amp_parts
            for st in sub_toks:
                key = strip_accents_lower(st)
                if key not in ALL_CLASSICAL_COMPOSERS:
                    continue
                canon = ALL_CLASSICAL_COMPOSERS[key]
                if canon in excluded_arrangers:
                    continue
                # Guard performing composers acting purely as conductor/pianist on another composer's work
                if key in PERFORMING_COMPOSERS and aa_norm and key in aa_norm:
                    surname = key.split()[-1]
                    if surname not in track_norm and key not in track_norm:
                        continue
                if canon not in rc_found:
                    rc_found.append(canon)

        # Toy Symphony historical attribution cleanup (Roon lists both Leopold Mozart and Haydn)
        if ("toy symphony" in track_norm or "cassatio ex g" in track_norm) and "Leopold Mozart" in rc_found and "Joseph Haydn" in rc_found:
            rc_found = [c for c in rc_found if c != "Joseph Haydn"]

        if rc_found:
            return "; ".join(rc_found), "roon_track_credits", "Rule 3: per-track composer from verified Roon track credits"

    # 3. Track's own title / filename / roon_work cues (composer prefix, catalog numbers, work signatures)
    for cand in (eff_title, re.sub(r"^\s*\d{1,3}[\s._-]+", "", fn_stem)):
        if not cand:
            continue
        m_pre = re.match(r"^\s*([A-Za-zÀ-ÖØ-öø-ÿ\.\-\s']{3,45}?)\s*(?::|\s+-\s+)\s+(.+)$", cand)
        if m_pre:
            cand_k = strip_accents_lower(m_pre.group(1))
            if cand_k in ALL_CLASSICAL_COMPOSERS:
                return (
                    ALL_CLASSICAL_COMPOSERS[cand_k],
                    "track_title_composer_prefix",
                    "Rule 3: per-track composer extracted from track title/filename prefix",
                )

    # Catalog-number & unambiguous classical work signatures (fixes mixed-composer albums lacking Roon credits, e.g. [374], [264])
    if re.search(r"\bBWV\s*\d+", track_text, re.I):
        return "Johann Sebastian Bach", "classical_catalog_id", "Rule 3: per-track composer inferred from BWV catalog number"
    if re.search(r"(?:\bKV\.?\s*\d+|\bK\.?\s*\d{2,3}\b)", track_text, re.I) and not re.search(r"\bL\.?\s*\d+", track_text, re.I):
        return "Wolfgang Amadeus Mozart", "classical_catalog_id", "Rule 3: per-track composer inferred from Köchel (K./KV) catalog number"
    if re.search(r"\bWoO\.?\s*\d+", track_text, re.I):
        return "Ludwig van Beethoven", "classical_catalog_id", "Rule 3: per-track composer inferred from WoO catalog number"
    if re.search(r"\bRV\.?\s*\d+", track_text, re.I):
        return "Antonio Vivaldi", "classical_catalog_id", "Rule 3: per-track composer inferred from RV catalog number"
    if re.search(r"\bWWV\s*\d+", track_text, re.I):
        return "Richard Wagner", "classical_catalog_id", "Rule 3: per-track composer inferred from WWV catalog number"
    if re.search(r"\bHWV\.?\s*\d+", track_text, re.I):
        return "George Frideric Handel", "classical_catalog_id", "Rule 3: per-track composer inferred from HWV catalog number"

    # Unambiguous work-signature disambiguation on multi-composer albums
    if "butterfly lovers" in track_norm:
        return "Gang Chen; Zhanhao He", "classical_work_signature", "Rule 3: per-track composer from Butterfly Lovers work signature"
    if any(w in track_norm for w in ("petrouchka", "petrushka", "sacre du printemps", "rite of spring")):
        return "Igor Stravinsky", "classical_work_signature", "Rule 3: per-track composer from Stravinsky work signature"
    if "beethoven" in alb_norm and (
        ("violin concerto" in track_norm and re.search(r"\bop\s*61\b", track_norm))
        or ("triple concerto" in track_norm and re.search(r"\bop\s*56\b", track_norm))
    ):
        return "Ludwig van Beethoven", "classical_work_signature", "Rule 3: per-track composer from Beethoven Op. 61 / Op. 56 work signature"
    if "brahms" in alb_norm and "double concerto" in track_norm and re.search(r"\bop\s*102\b", track_norm):
        return "Johannes Brahms", "classical_work_signature", "Rule 3: per-track composer from Brahms Double Concerto Op. 102 work signature"
    if "nono" in alb_norm and ("como una ola de fuerza y luz" in track_norm or "sofferte onde serene" in track_norm):
        return "Luigi Nono", "classical_work_signature", "Rule 3: per-track composer from Luigi Nono work signature"
    if "manzoni" in alb_norm and ("masse" in track_norm and "varese" in track_norm):
        return "Giacomo Manzoni", "classical_work_signature", "Rule 3: per-track composer from Giacomo Manzoni work signature"

    # 4. Single-composer classical album fallback ONLY (never smears multi-composer albums!)
    if album_single_composer_safe:
        return album_single_composer_safe, "artist_composer_policy", "Rule 3: single-composer classical album fallback"

    return None, None, "no_track_composer_resolved"


# ---------- Option 1: Orchestral ALBUMARTIST (`Conductor / Orchestra` | `Soloist / Conductor / Orchestra`) & Per-Track `CONDUCTOR` ----------

def scan_canonical_entities(text: str, lookup: dict[str, str]) -> list[str]:
    """Find canonical orchestras/conductors longest-key-first (blanking matched spans), ordered by first appearance."""
    if not text:
        return []
    norm = strip_accents_lower(text)
    found_pos: dict[str, int] = {}
    for k, canon in sorted(lookup.items(), key=lambda x: -len(x[0])):
        pat = re.compile(rf"\b{re.escape(k)}\b")
        m = pat.search(norm)
        if m:
            if canon not in found_pos or m.start() < found_pos[canon]:
                found_pos[canon] = m.start()
            # Blank with equal-length spaces so character offsets stay exact!
            norm = pat.sub(lambda mm: " " * len(mm.group(0)), norm)
    return [canon for canon, _ in sorted(found_pos.items(), key=lambda kv: kv[1])]


def canonicalize_conductor_value(raw: str | None) -> str | None:
    """Clean whitespace and canonicalize/deduplicate `;`-separated CONDUCTOR strings."""
    if not raw:
        return None
    parts: list[str] = []
    for tok in re.split(r"[;\n]+", str(raw)):
        clean = " ".join(tok.replace("\xa0", " ").split()).strip()
        if not clean or clean.lower() in GARBAGE_VALUES:
            continue
        k = strip_accents_lower(clean)
        canon = CANONICAL_CONDUCTORS.get(k, clean)
        if canon not in parts:
            parts.append(canon)
    return "; ".join(parts) if parts else None


def normalize_orchestral_albumartist(
    alb: dict[str, Any],
    flist: list[dict[str, Any]],
    roon_m: dict[str, Any] | None,
    roon_confirmed: bool,
    mb_m: dict[str, Any] | None,
    dc_m: dict[str, Any] | None,
    it_m: dict[str, Any] | None,
    matches: dict[str, dict[str, Any]],
    roon_track_by_file: dict[int, dict[str, Any]],
    roon_clean_aa: str | None,
    is_classical: bool,
    is_asian: bool,
) -> dict[str, Any]:
    """Standardize orchestral & concerto classical ALBUMARTIST under Option 1:
      - Pure orchestral: `Conductor / Orchestra`
      - Concerto / vocal with orchestra: `Soloist(s) / Conductor / Orchestra`
      - Standardized canonical orchestra & conductor names across the library
      - Returns metadata used for accurate per-track CONDUCTOR resolution
    """
    empty = {
        "albumartist": None,
        "conductors": [],
        "orchestras": [],
        "soloists": [],
        "directed_by_soloist": None,
        "is_mixed_solo_orchestral": False,
        "has_partial_track_conductors": False,
    }
    if not is_classical or not flist:
        return empty

    loc_aa = (alb.get("local_albumartist") or "").strip()
    if strip_accents_lower(loc_aa) in ("various artists", "various"):
        return empty

    # Guard predominantly solo piano box sets (e.g., [26] Chopin The Piano Works 176t with only ~6 concerto tracks)
    existing_cond_tracks = sum(1 for f in flist if (f.get("conductor") or "").strip())
    if len(flist) >= 30 and existing_cond_tracks > 0 and (existing_cond_tracks / len(flist)) < 0.25:
        return empty

    dp = alb.get("dir_path") or ""
    loc_alb = alb.get("local_album") or ""
    dp_clean = re.sub(r"\s*[–-]\s*Complete Recordings On DG", "", dp)

    # Identify explicit instrument-tagged soloists in local_albumartist (e.g., 'André Previn (piano)' on [303])
    paren_soloist_keys: set[str] = set()
    for m_sp in INSTRUMENT_SOLOIST_PAREN_RE.finditer(loc_aa):
        nm = re.sub(r"^\s*with\s+", "", m_sp.group(1), flags=re.I).strip(" ,;/")
        if nm:
            paren_soloist_keys.add(strip_accents_lower(nm))

    # Identify "Directed from the piano by ..." (match dp and loc_alb separately so regex never crosses into album title!)
    directed_by_soloist: str | None = None
    for cand_dir_txt in (dp, loc_alb):
        m_dir = DIRECTED_FROM_KEYBOARD_RE.search(cand_dir_txt)
        if m_dir:
            directed_by_soloist = CANONICAL_SOLOIST_FIXES.get(
                strip_accents_lower(m_dir.group(1).strip()),
                m_dir.group(1).strip(),
            )
            break

    # Step 1: Primary local + confirmed Roon sources (do NOT pollute orchestra list with conflicting MB/Discogs editions!)
    primary_chunks: list[str] = [loc_aa, dp_clean, loc_alb]
    if roon_confirmed and roon_clean_aa:
        primary_chunks.append(roon_clean_aa)

    track_cond_known: list[bool] = []
    for f in flist:
        has_local_c = bool((f.get("conductor") or "").strip())
        if has_local_c:
            primary_chunks.append(f["conductor"])
        if (f.get("artist") or "").strip():
            primary_chunks.append(f["artist"])
        rtr = roon_track_by_file.get(f["id"])
        rc = (rtr.get("roon_credits") or "") if (roon_confirmed and rtr and rtr.get("status") in ("matched", "title_diff", "missing_local_title")) else ""
        if rc and passes_script_guard(rc, is_asian):
            primary_chunks.append(rc)
        # Only count tracks with explicit conductor tag OR non-empty confirmed Roon credits when detecting mixed solo+orchestral albums!
        if existing_cond_tracks > 0:
            track_cond_known.append(has_local_c)
        elif rc:
            track_cond_known.append(bool(scan_canonical_entities(rc, CANONICAL_CONDUCTORS)))

    primary_combined = " | ".join(x for x in primary_chunks if x)
    orchestras = scan_canonical_entities(primary_combined, CANONICAL_ORCHESTRAS)
    raw_conductors = scan_canonical_entities(primary_combined, CANONICAL_CONDUCTORS)

    # Step 2: Only consult confirmed external MB/Discogs/iTunes to FILL missing orchestra or missing conductor!
    if not orchestras or (not raw_conductors and not directed_by_soloist):
        ext_chunks: list[str] = []
        if mb_m and passes_script_guard(mb_m.get("remote_artist"), is_asian):
            ext_chunks.append(mb_m["remote_artist"])
        if dc_m and passes_script_guard(dc_m.get("remote_artist"), is_asian):
            ext_chunks.append(dc_m["remote_artist"])
        if it_m and passes_script_guard(it_m.get("remote_artist"), is_asian):
            ext_chunks.append(it_m["remote_artist"])
        elif mb_m and (alb.get("mb_same_release_prob") or 0) >= 0.90 and "itunes" in matches:
            it_cand = matches["itunes"].get("remote_artist") or ""
            if passes_script_guard(it_cand, is_asian):
                mb_words = {w for w in strip_accents_lower(mb_m.get("remote_artist") or "").split() if len(w) >= 5}
                it_words = {w for w in strip_accents_lower(it_cand).split() if len(w) >= 5}
                if len(mb_words & it_words) >= 2:
                    ext_chunks.append(it_cand)
        if ext_chunks:
            ext_combined = " | ".join(ext_chunks)
            if not orchestras:
                orchestras = scan_canonical_entities(ext_combined, CANONICAL_ORCHESTRAS)
            if not raw_conductors and not directed_by_soloist:
                raw_conductors = scan_canonical_entities(ext_combined, CANONICAL_CONDUCTORS)

    # Filter false conductor matches:
    # 1. Igor Stravinsky is conductor ONLY when explicitly listed in local_albumartist or track ARTIST (NOT folder work title like [105]!)
    # 2. Instrument-tagged soloists (e.g. 'André Previn (piano)' on [303]) stay soloists when another conductor leads
    loc_aa_norm = strip_accents_lower(loc_aa)
    loc_art_norm = strip_accents_lower(" ".join((f.get("artist") or "") for f in flist))
    conductors: list[str] = []
    for cond in raw_conductors:
        ck = strip_accents_lower(cond)
        if ck == "igor stravinsky":
            if not ("stravinsky" in loc_aa_norm or "stravinsky" in loc_art_norm):
                continue
        if ck in paren_soloist_keys and len(raw_conductors) > 1:
            if ck == "andre previn" and "Leonard Bernstein" in raw_conductors:
                continue
        if cond not in conductors:
            conductors.append(cond)

    if not orchestras or (not conductors and not directed_by_soloist):
        return empty

    # Extract featured soloists strictly from primary album artist credit lines (never random background track credits!)
    soloist_sources: list[str] = []
    if loc_aa:
        soloist_sources.append(loc_aa)
    if roon_confirmed and roon_clean_aa:
        soloist_sources.append(roon_clean_aa)
    # Use top folder performer list when local_albumartist is empty (e.g., [48], [115], [214])
    if not loc_aa and dp:
        top_part = dp.split("/")[0]
        if not re.match(r"^\d{5,}", top_part):
            soloist_sources.append(re.sub(r"\s*[–-]\s*Complete Recordings.*$", "", top_part))

    cond_keys = {strip_accents_lower(c) for c in conductors}
    orch_keys = {strip_accents_lower(o) for o in orchestras}
    soloists: list[str] = []

    for src_txt in soloist_sources:
        # Split on newlines, ';', '/', ',', '&', '•'
        for raw_tok in re.split(r"[\r\n;/,•&]+", src_txt):
            tok = raw_tok.strip()
            if not tok:
                continue
            tok = re.sub(r"\s*\([^)]*\)\s*", " ", tok).strip()
            tok = re.sub(r"^\s*(?:with|feat\.?|featuring)\s+", "", tok, flags=re.I).strip()
            tok = re.sub(r"\s+\d+$", "", tok).strip()
            tok = " ".join(tok.replace("\u2010", "-").replace("\xa0", " ").split()).strip(" .")
            if not tok or len(tok) < 3:
                continue
            if not passes_script_guard(tok, is_asian):
                continue
            tk = strip_accents_lower(tok)
            if tk in GARBAGE_VALUES or tk in ("various artists", "various", "unknown artist"):
                continue
            if is_dead_composer(tok) or tk in ("igor stravinsky", "pierre boulez", "benjamin britten"):
                # Don't add composers as soloists (Stravinsky/Boulez/Bernstein conductors are already in conductors)
                continue
            if tk in CANONICAL_ORCHESTRAS or tk in orch_keys or scan_canonical_entities(tok, CANONICAL_ORCHESTRAS):
                continue
            if tk in CANONICAL_CONDUCTORS or tk in cond_keys:
                # Exception: André Previn (piano) on [303] IS a soloist!
                if tk in paren_soloist_keys and tk not in cond_keys:
                    pass
                else:
                    continue
            if NON_SOLOIST_CHOIR_RE.search(tok) or NON_SOLOIST_ORCH_FRAGMENT_RE.search(tok):
                continue
            # Reject fragments like "Berlin" split from "Radio-Symphonie-Orchester, Berlin" or "Sir" or "Japan"
            if tk in ("berlin", "vienna", "wien", "london", "paris", "japan", "new york", "chicago", "dresden", "boston", "sir", "dame"):
                continue
            # Reject album-title leakage
            if loc_alb and tk == strip_accents_lower(loc_alb):
                continue
            canon_sol = CANONICAL_SOLOIST_FIXES.get(tk, tok)
            if canon_sol not in soloists and strip_accents_lower(canon_sol) not in cond_keys:
                soloists.append(canon_sol)

    # Full multi-cast operas (5+ cast vocalists like Verdi's Aida [361]-[363]) -> clean `Conductor / Orchestra`
    if len(soloists) >= 5:
        soloists = []

    if directed_by_soloist and directed_by_soloist not in soloists and strip_accents_lower(directed_by_soloist) not in cond_keys:
        soloists.insert(0, directed_by_soloist)

    ordered: list[str] = []
    for part in (*soloists, *conductors, *orchestras):
        if part and part not in ordered:
            ordered.append(part)

    # Detect mixed solo + orchestral albums (only counting tracks where conductor presence/absence is explicitly known!)
    has_partial_track_conductors = any(track_cond_known) and not all(track_cond_known)
    has_solo_titles = any(SOLO_PIECE_TITLE_RE.search(f.get("title") or f.get("filename") or "") for f in flist)
    is_mixed_solo_orchestral = has_partial_track_conductors or has_solo_titles

    return {
        "albumartist": " / ".join(ordered) if ordered else None,
        "conductors": conductors,
        "orchestras": orchestras,
        "soloists": soloists,
        "directed_by_soloist": directed_by_soloist,
        "is_mixed_solo_orchestral": is_mixed_solo_orchestral,
        "has_partial_track_conductors": has_partial_track_conductors,
    }


def resolve_track_conductor(
    f: dict[str, Any],
    f_role: dict[str, Any],
    rtr_f: dict[str, Any] | None,
    rtr_track_aligned: bool,
    roon_confirmed: bool,
    tr_rec: dict[str, Any] | None,
    orch_plan: dict[str, Any],
    is_classical: bool,
) -> tuple[str | None, str | None, str]:
    """Resolve accurate per-track CONDUCTOR without leaking onto solo piano/chamber/non-musical tracks."""
    eff_title = (
        (f.get("title") or "").strip()
        or (tr_rec.get("remote_title") if tr_rec else "")
        or (rtr_f.get("roon_clean_title") if (rtr_track_aligned and rtr_f) else "")
        or ""
    )
    if eff_title and NON_MUSICAL_TRACK_RE.search(eff_title):
        return None, None, "non_musical_interlude"

    # 1. Existing non-blank embedded CONDUCTOR (canonicalized & deduplicated, e.g. [303] Bernstein dup, [212] Sir Neville)
    raw_cur = (f.get("conductor") or "").strip()
    if raw_cur:
        canon_cur = canonicalize_conductor_value(raw_cur)
        # On [303] Shostakovich Piano Concerto No. 1, André Previn is the pianist and Bernstein is the conductor
        if canon_cur == "Leonard Bernstein; André Previn" and "Leonard Bernstein" in orch_plan.get("conductors", []):
            canon_cur = "Leonard Bernstein"
        return canon_cur, "conductor_canonicalized", "Option 1: canonicalize/deduplicate existing CONDUCTOR"

    # 2. Extracted conductor from multiline Qobuz artist credits (e.g. [43] Andris Veismanis)
    if f_role.get("proposed_conductor"):
        canon_ml = canonicalize_conductor_value(f_role["proposed_conductor"])
        if canon_ml:
            return canon_ml, "artist_composer_policy", "Extracted conductor from multi-line artist credits"

    if not is_classical or not orch_plan.get("orchestras"):
        return None, None, "non_orchestral"

    # 3. Track's own verified Roon credits (exact per-track conductor on multi-conductor & mixed solo/orchestral albums!)
    rc_present = bool(
        roon_confirmed
        and rtr_f
        and rtr_f.get("roon_credits")
        and (rtr_track_aligned or rtr_f.get("status") in ("matched", "title_diff", "missing_local_title"))
    )
    if rc_present and rtr_f:
        rc_conds = scan_canonical_entities(rtr_f["roon_credits"], CANONICAL_CONDUCTORS)
        # Exclude Igor Stravinsky unless he is actually a conductor of this album (e.g., [153])
        alb_conds = set(orch_plan.get("conductors") or [])
        rc_conds = [c for c in rc_conds if c != "Igor Stravinsky" or "Igor Stravinsky" in alb_conds]
        if rc_conds:
            return "; ".join(rc_conds), "roon_track_credits", "Option 1: per-track CONDUCTOR from verified Roon track credits"
        # If this album has verified Roon partial-track conductors (like [48] Sonata 4, [115] Ballades/Fantasias, [213] Gaspard),
        # absence of conductor in verified Roon credits means this track is a SOLO work -> do NOT smear album conductor!
        if orch_plan.get("has_partial_track_conductors") and not re.search(r"\b(?:concerto|symphony|overture)\b", eff_title, re.I):
            return None, None, "solo_track_in_mixed_album"

    # 4. Track's own embedded ARTIST field (e.g. [124] T5 'Fritz Reiner', [313] 'Otto Klemperer')
    if (f.get("artist") or "").strip():
        art_conds = scan_canonical_entities(f["artist"], CANONICAL_CONDUCTORS)
        alb_conds = set(orch_plan.get("conductors") or [])
        art_conds = [c for c in art_conds if c != "Igor Stravinsky" or "Igor Stravinsky" in alb_conds]
        if art_conds:
            return "; ".join(art_conds), "track_artist_conductor", "Option 1: per-track CONDUCTOR from track artist credit"

    # 5. Single-conductor orchestral album fallback (guarded against mixed solo/chamber tracks!)
    alb_conds_list = orch_plan.get("conductors") or []
    if orch_plan.get("directed_by_soloist") and not alb_conds_list:
        return orch_plan["directed_by_soloist"], "orchestral_policy_option1", "Option 1: keyboard-directed CONDUCTOR"
    if len(alb_conds_list) == 1:
        is_explicit_orchestral_title = bool(re.search(r"\b(?:concerto|symphony|overture)\b", eff_title, re.I))
        if (not orch_plan.get("has_partial_track_conductors") or is_explicit_orchestral_title):
            if not (eff_title and SOLO_PIECE_TITLE_RE.search(eff_title) and not is_explicit_orchestral_title):
                return alb_conds_list[0], "orchestral_policy_option1", "Option 1: standardized CONDUCTOR for orchestral album"

    return None, None, "no_conductor_resolved"


# ---------- Rule 6: Classical WORK / PART / MOVEMENT Parser ----------

def roman_or_int(token: str | None) -> tuple[int | None, str | None]:
    if not token:
        return None, None
    t = token.strip().upper().rstrip(".")
    if t.isdigit():
        return int(t), "arabic"
    if t in ROMAN_MAP:
        return ROMAN_MAP[t], "roman"
    return None, None


def infer_work_from_album(album_title: str | None, dir_path: str) -> str | None:
    src = (album_title or "").strip()
    if not src:
        src = dir_path.split("/")[-1]
    # Strip leading composer prefix like "Mahler: " or "Gustav Mahler "
    m_pre = COMPOSER_PREFIX_RE.match(src)
    if m_pre and is_dead_composer(m_pre.group(1)):
        src = m_pre.group(2).strip()
    else:
        for k in sorted(DEAD_CLASSICAL_COMPOSERS.keys(), key=lambda x: -len(x)):
            if len(k) >= 5 and strip_accents_lower(src).startswith(k + " "):
                src = src[len(k):].strip(" :-–—")
                break
    return src or None


def parse_classical_track_work_part(
    title: str | None,
    album_title: str | None,
    dir_path: str,
    composer: str | None,
    existing_work: str | None,
    existing_section: str | None,
    existing_part: str | None = None,
) -> dict[str, Any]:
    """Identify WORK/SECTION/PART/MOVEMENT issues and propose structured classical fields."""
    issues: list[str] = []
    if not existing_work:
        issues.append("missing_work_tag")
    if not composer or composer.strip().lower() in GARBAGE_VALUES:
        issues.append("garbage_composer" if composer else "missing_composer")

    raw_t = (title or "").strip()
    if not raw_t:
        issues.append("untagged_classical")
        return {
            "title_pattern": "untagged_no_title",
            "issues": issues,
            "severity": "critical",
            "proposed_work": infer_work_from_album(album_title, dir_path),
            "proposed_work_catalog_id": None,
            "proposed_section": None,
            "proposed_movement_number": None,
            "proposed_movement_name": None,
            "numbering_style": None,
            "parse_confidence": "manual_needed",
        }

    # Skip applause / speech / spoken intro tracks
    if re.search(r"\b(applause|announcement|spoken|introduction by)\b", raw_t, re.I):
        return {
            "title_pattern": "non_musical_interlude",
            "issues": ["non_musical_track"],
            "severity": "low",
            "proposed_work": None,
            "proposed_work_catalog_id": None,
            "proposed_section": None,
            "proposed_movement_number": None,
            "proposed_movement_name": raw_t,
            "numbering_style": None,
            "parse_confidence": "high",
        }

    working = raw_t
    # 1. Strip baked-in composer prefix ("Ludwig van Beethoven: ...")
    m_cp = COMPOSER_PREFIX_RE.match(working)
    if m_cp and is_dead_composer(m_cp.group(1)):
        issues.append("composer_prefix_in_title")
        working = m_cp.group(2).strip()

    cat_match = CATALOG_ID_RE.search(working)
    cat_id = cat_match.group(1).strip() if cat_match else None

    # 2. Check Inverted Bracket Work: "1. Trauermarsch ... [Symphony No.5 in C sharp minor]"
    m_inv = INVERTED_BRACKET_WORK_RE.match(working)
    if m_inv:
        issues.append("inverted_bracket_work")
        mnum, nstyle = roman_or_int(m_inv.group(1) or m_inv.group(2))
        mname = m_inv.group(3).strip()
        wname = m_inv.group(4).strip()
        return {
            "title_pattern": "inverted_bracket_work",
            "issues": issues,
            "severity": "high",
            "proposed_work": wname,
            "proposed_work_catalog_id": (CATALOG_ID_RE.search(wname).group(1) if CATALOG_ID_RE.search(wname) else cat_id),
            "proposed_section": None,
            "proposed_movement_number": mnum,
            "proposed_movement_name": mname,
            "numbering_style": nstyle,
            "parse_confidence": "high",
        }

    # 3. Check Bare Movement (no Work context in TITLE): "I. Andante comodo"
    if BARE_MVT_TEMPO_RE.match(working) and len(working) < 75 and not cat_id:
        issues.append("bare_movement_no_work")
        m_bm = re.match(r"^\s*(?:([IVX]{1,6})|(\d{1,2}))[\.\):\-]\s*(.+)$", working)
        if m_bm:
            mnum, nstyle = roman_or_int(m_bm.group(1) or m_bm.group(2))
            mname = m_bm.group(3).strip()
        else:
            mnum, nstyle, mname = None, None, working
        inferred_work = existing_work or infer_work_from_album(album_title, dir_path)
        return {
            "title_pattern": "bare_movement_no_work",
            "issues": issues,
            "severity": "critical",
            "proposed_work": inferred_work,
            "proposed_work_catalog_id": (CATALOG_ID_RE.search(inferred_work or "").group(1) if CATALOG_ID_RE.search(inferred_work or "") else None),
            "proposed_section": existing_section,
            "proposed_movement_number": mnum,
            "proposed_movement_name": mname,
            "numbering_style": nstyle,
            "parse_confidence": "medium" if inferred_work else "manual_needed",
        }

    # 4. Check Three-Level Hierarchy: "Préludes - Book 1 - 1. Danseuses de Delphes" or "Symphony No.3 / Part 2 4. Sehr langsam..."
    m_3l = THREE_LEVEL_PART_RE.match(working)
    if m_3l:
        issues.append("three_level_hierarchy")
        issues.append("monolithic_title_unsplit")
        wname = m_3l.group(1).strip(" :-–—/")
        sname = m_3l.group(2).strip()
        rest = m_3l.group(3).strip()
        m_num = re.match(r"^(?:([IVX]{1,6})|(\d{1,2}))\.\s+(.+)$", rest)
        if m_num:
            mnum, nstyle = roman_or_int(m_num.group(1) or m_num.group(2))
            mname = m_num.group(3).strip()
        else:
            mnum, nstyle, mname = None, None, rest
        return {
            "title_pattern": "three_level_work_part_mvt",
            "issues": issues,
            "severity": "high",
            "proposed_work": wname,
            "proposed_work_catalog_id": cat_id,
            "proposed_section": sname,
            "proposed_movement_number": mnum,
            "proposed_movement_name": mname,
            "numbering_style": nstyle,
            "parse_confidence": "high",
        }

    # 5. Monolithic "Work: Movement" / "Work - I. Movement" / "Work - No. 1 ..."
    for idx_pat, pat in enumerate(SPLIT_WORK_MVT_PATTERNS):
        m = pat.match(working)
        if not m:
            continue
        if idx_pat in (0, 1, 3, 4):
            wname = m.group(1).strip(" :-–—/")
            mnum, nstyle = roman_or_int(m.group(2))
            mname = m.group(3).strip()
            issues.append("monolithic_title_unsplit")
            return {
                "title_pattern": "monolithic_work_numbered_mvt",
                "issues": issues,
                "severity": "medium",
                "proposed_work": wname,
                "proposed_work_catalog_id": cat_id,
                "proposed_section": existing_section,
                "proposed_movement_number": mnum,
                "proposed_movement_name": mname,
                "numbering_style": nstyle,
                "parse_confidence": "high",
            }
        elif idx_pat == 2:
            # "Études (12), Op. 10 - No. 1 in C Major..."
            wname = m.group(1).strip(" :-–—/")
            mname = m.group(2).strip()
            mnum = int(m.group(3))
            issues.append("monolithic_title_unsplit")
            return {
                "title_pattern": "monolithic_cycle_piece",
                "issues": issues,
                "severity": "medium",
                "proposed_work": wname,
                "proposed_work_catalog_id": cat_id,
                "proposed_section": existing_section,
                "proposed_movement_number": mnum,
                "proposed_movement_name": mname,
                "numbering_style": "no_prefix",
                "parse_confidence": "high",
            }
        else:
            # Unnumbered "Work: Movement" or "Work - Movement"
            wname = m.group(1).strip(" :-–—/")
            mname = m.group(2).strip()
            issues.append("monolithic_title_unsplit")
            return {
                "title_pattern": "monolithic_work_unnumbered_mvt",
                "issues": issues,
                "severity": "medium",
                "proposed_work": wname,
                "proposed_work_catalog_id": cat_id,
                "proposed_section": existing_section,
                "proposed_movement_number": None,
                "proposed_movement_name": mname,
                "numbering_style": None,
                "parse_confidence": "medium",
            }

    # 6. Single-movement work or standalone piece (e.g. "Toccata in C Minor, BWV 911", "Ballade No.3 in A flat major, Op.47")
    if existing_work:
        ex_mnum, ex_style, ex_mname = None, None, None
        if existing_part:
            parsed_ex = parse_roon_movement_fields(existing_part)
            ex_mnum = parsed_ex["mvt_num"]
            ex_style = parsed_ex["style"]
            ex_mname = parsed_ex["mvt_name"] or existing_part.strip()
        return {
            "title_pattern": "existing_work_tagged",
            "issues": [i for i in issues if i != "missing_work_tag"],
            "severity": "low",
            "proposed_work": existing_work.strip(),
            "proposed_work_catalog_id": cat_id,
            "proposed_section": existing_section,
            "proposed_movement_number": ex_mnum,
            "proposed_movement_name": ex_mname or working,
            "numbering_style": ex_style,
            "parse_confidence": "high",
        }

    return {
        "title_pattern": "standalone_work_no_work_tag",
        "issues": issues,
        "severity": "low",
        "proposed_work": working,
        "proposed_work_catalog_id": cat_id,
        "proposed_section": None,
        "proposed_movement_number": None,
        "proposed_movement_name": None,
        "numbering_style": None,
        "parse_confidence": "medium" if cat_id else "low",
    }


# ---------- Shared Hygiene, Ordering & Invariant Helpers ----------

CORE_TEXT_FIELDS: frozenset[str] = frozenset({
    "TITLE",
    "ALBUM",
    "ALBUMARTIST",
    "ARTIST",
    "COMPOSER",
    "CONDUCTOR",
    "LABEL",
    "WORK",
    "PART",
    "SECTION",
    "GROUPING",
    "MOVEMENTNAME",
})

ENTITY_FIELDS: frozenset[str] = frozenset({
    "ALBUMARTIST",
    "ARTIST",
    "COMPOSER",
    "CONDUCTOR",
})

_SUPPORTED_PROD_CONTAINERS: frozenset[str] = frozenset({
    "vorbis_utf8",
    "vorbis_after_alac_rewrap",
    "id3v2.4_utf8",
    "mp4_atoms",
})

_NUMERIC_TAG_RE = re.compile(r"^\s*0*(\d+)(?:\s*/\s*0*(\d+))?\s*$")
_LEADING_INT_RE = re.compile(r"^\s*0*(\d+)")
_FN_DISC_TRACK_RE = re.compile(r"^0*(\d+)[-.]0*(\d+)\b")
_FN_TRACK_RE = re.compile(r"^0*(\d+)\b")


def _parse_numeric_tag_int(val: Any) -> int | None:
    """Parse leading integer from a strict numeric tag (`'1'`, `'01/12'`); return None for garbage like `'CD'`."""
    if val is None:
        return None
    m = _NUMERIC_TAG_RE.match(str(val))
    return int(m.group(1)) if m else None


def _parse_leading_int(val: Any) -> int | None:
    """Parse leading positive integer from a tag string."""
    if val is None:
        return None
    m = _LEADING_INT_RE.match(str(val))
    return int(m.group(1)) if m else None


def _normalize_entity_field(raw_val: str | None) -> str | None:
    """Clean Unicode and canonicalize `; `-separated entity names (preserving order)."""
    if not raw_val:
        return None
    cleaned = clean_unicode_text(str(raw_val))
    if not cleaned:
        return None
    parts: list[str] = []
    for tok in re.split(r"\s*;\s*", cleaned):
        c = canonicalize_entity_name(tok)
        if c and c not in parts:
            parts.append(c)
    return "; ".join(parts) if parts else None


def _normalize_artist_tokens(raw_val: str | None) -> tuple[str | None, dict[str, list[str]]]:
    """Split multi-value artists respecting NEVER_SPLIT, canonicalize names, and separate production credits."""
    if not raw_val:
        return None, {}
    cleaned = clean_unicode_text(str(raw_val))
    if not cleaned:
        return None, {}
    tokens = [
        canonicalize_entity_name(t)
        for t in split_multivalue_artists(cleaned, allow_slash=True, never_split=NEVER_SPLIT)
    ]
    tokens = [t for t in tokens if t]
    performers, credits = separate_production_credits(tokens)
    canon_credits: dict[str, list[str]] = {}
    for role, names in credits.items():
        clean_names = [canonicalize_entity_name(n) for n in names]
        clean_names = [n for n in clean_names if n]
        if clean_names:
            canon_credits[role] = clean_names
    return ("; ".join(performers) if performers else None), canon_credits


def _normalize_albumartist_value(raw_val: str | None) -> str | None:
    """Split multi-value ALBUMARTIST respecting NEVER_SPLIT and canonicalize entity names."""
    if not raw_val:
        return None
    cleaned = clean_unicode_text(str(raw_val))
    if not cleaned:
        return None
    tokens = [
        canonicalize_entity_name(t)
        for t in split_multivalue_artists(cleaned, allow_slash=True, never_split=NEVER_SPLIT)
    ]
    tokens = [t for t in tokens if t]
    return "; ".join(tokens) if tokens else None


def _numeric_track_sort_key(
    file_row: dict[str, Any],
    staged_tags_for_file: dict[str, str],
    rec_row: dict[str, Any] | None,
) -> tuple[int, int, str]:
    """Return numeric `(disc_num, track_num, filename)` sort key using staged, local, reconciled, and filename info."""
    fn = file_row.get("filename") or ""
    fn_dt = _FN_DISC_TRACK_RE.match(fn)
    fn_t = _FN_TRACK_RE.match(fn)

    disc_num = (
        _parse_numeric_tag_int(staged_tags_for_file.get("DISCNUMBER"))
        or _parse_numeric_tag_int(file_row.get("discnumber"))
        or (_parse_leading_int(rec_row.get("remote_disc")) if rec_row else None)
        or (int(fn_dt.group(1)) if fn_dt and 1 <= int(fn_dt.group(1)) <= 20 else None)
        or 1
    )

    fn_track_fallback: int | None = None
    if fn_dt and 1 <= int(fn_dt.group(1)) <= 20 and 1 <= int(fn_dt.group(2)) <= 999:
        fn_track_fallback = int(fn_dt.group(2))
    elif fn_t:
        cand_t = int(fn_t.group(1))
        if 1 <= cand_t <= 999:
            fn_track_fallback = cand_t

    track_num = (
        _parse_numeric_tag_int(staged_tags_for_file.get("TRACKNUMBER"))
        or _parse_numeric_tag_int(file_row.get("tracknumber"))
        or (_parse_leading_int(rec_row.get("remote_track")) if rec_row else None)
        or fn_track_fallback
        or 999999
    )
    return (disc_num, track_num, fn)


def _enforce_classical_movement_totals(
    prop_conn: sqlite3.Connection,
    orig_conn: sqlite3.Connection | None = None,
) -> int:
    """Ensure `MOVEMENTNUMBER <= MOVEMENTTOTAL` across every `(source_album_id, WORK)` group."""
    staged_rows = prop_conn.execute(
        """
        SELECT source_file_id, source_album_id, rel_path, abs_path, file_size, mtime_ns,
               audio_format, rollout_phase, target_container, tag_key, action,
               current_value, proposed_value, reviewer_override
        FROM proposed_file_tags
        WHERE review_decision != 'rejected'
          AND action != 'remove_noise'
          AND tag_key IN ('WORK', 'MOVEMENTNUMBER', 'MOVEMENTTOTAL')
        """
    ).fetchall()

    by_file: dict[int, dict[str, Any]] = {}
    for r in staged_rows:
        fid = r[0]
        entry = by_file.setdefault(
            fid,
            {
                "source_file_id": fid,
                "source_album_id": r[1],
                "rel_path": r[2],
                "abs_path": r[3],
                "file_size": r[4],
                "mtime_ns": r[5],
                "audio_format": r[6],
                "rollout_phase": r[7],
                "target_container": r[8],
                "tags": {},
                "has_staged_mt": False,
                "mt_curr": None,
            },
        )
        tk = r[9]
        val = r[13] if r[13] is not None else r[12]
        entry["tags"][tk] = val
        if tk == "MOVEMENTTOTAL":
            entry["has_staged_mt"] = True
            entry["mt_curr"] = r[11]

    has_cwp = prop_conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='classical_work_part_issues'"
    ).fetchone()
    cwp_by_file: dict[int, tuple[int, str | None, int | None, int | None]] = {}
    if has_cwp:
        for r in prop_conn.execute(
            """
            SELECT source_file_id, source_album_id, proposed_work,
                   proposed_movement_number, proposed_movement_total
            FROM classical_work_part_issues
            WHERE review_decision != 'rejected' AND proposed_work IS NOT NULL
            """
        ):
            cwp_by_file[r[0]] = (r[1], r[2], r[3], r[4])

    orig_by_file: dict[int, dict[str, Any]] = {}
    if orig_conn is not None:
        for r in orig_conn.execute(
            """
            SELECT ft.file_id, a.id AS source_album_id, f.rel_path, f.abs_path,
                   f.file_size, f.mtime_ns, f.audio_format, f.codec,
                   ft.normalized_key, ft.value_text
            FROM file_tags ft
            JOIN files f ON f.id = ft.file_id
            JOIN albums a ON a.dir_path = f.dir_path
            WHERE f.is_audio = 1
              AND ft.is_foreign = 0
              AND ft.normalized_key IN ('work', 'movementnumber', 'movementtotal')
              AND ft.value_text IS NOT NULL
            ORDER BY ft.file_id, ft.tag_order
            """
        ):
            val_text = str(r[9])
            if not val_text.strip():
                continue
            fid = r[0]
            o_entry = orig_by_file.setdefault(
                fid,
                {
                    "source_file_id": fid,
                    "source_album_id": r[1],
                    "rel_path": r[2],
                    "abs_path": r[3],
                    "file_size": r[4],
                    "mtime_ns": r[5],
                    "audio_format": r[6] or "",
                    "codec": r[7],
                    "tags": {},
                },
            )
            o_entry["tags"].setdefault(str(r[8]).upper(), val_text)

        missing_meta_fids = [
            fid for fid in cwp_by_file
            if fid not in by_file and fid not in orig_by_file
        ]
        for chunk_start in range(0, len(missing_meta_fids), 500):
            chunk = missing_meta_fids[chunk_start : chunk_start + 500]
            ph = ",".join("?" for _ in chunk)
            for r in orig_conn.execute(
                f"""
                SELECT f.id, a.id AS source_album_id, f.rel_path, f.abs_path,
                       f.file_size, f.mtime_ns, f.audio_format, f.codec
                FROM files f
                JOIN albums a ON a.dir_path = f.dir_path
                WHERE f.id IN ({ph})
                """,
                chunk,
            ):
                orig_by_file[r[0]] = {
                    "source_file_id": r[0],
                    "source_album_id": r[1],
                    "rel_path": r[2],
                    "abs_path": r[3],
                    "file_size": r[4],
                    "mtime_ns": r[5],
                    "audio_format": r[6] or "",
                    "codec": r[7],
                    "tags": {},
                }

    groups: dict[tuple[int, str], list[dict[str, Any]]] = defaultdict(list)
    for fid in set(by_file.keys()) | set(cwp_by_file.keys()) | set(orig_by_file.keys()):
        st_entry = by_file.get(fid)
        cwp = cwp_by_file.get(fid)
        orig = orig_by_file.get(fid)
        aid = (
            st_entry["source_album_id"]
            if st_entry
            else (cwp[0] if cwp else (orig["source_album_id"] if orig else None))
        )
        if aid is None:
            continue
        tags = st_entry["tags"] if st_entry else {}
        orig_tags = orig["tags"] if orig else {}
        work = tags.get("WORK") or (cwp[1] if cwp else None) or orig_tags.get("WORK")
        if not work:
            continue
        mn = _parse_leading_int(tags.get("MOVEMENTNUMBER"))
        if mn is None and cwp is not None and cwp[2] is not None:
            mn = int(cwp[2])
        if mn is None:
            mn = _parse_leading_int(orig_tags.get("MOVEMENTNUMBER"))
        mt = _parse_leading_int(tags.get("MOVEMENTTOTAL"))
        if mt is None and cwp is not None and cwp[3] is not None:
            mt = int(cwp[3])
        if mt is None:
            mt = _parse_leading_int(orig_tags.get("MOVEMENTTOTAL"))
        cur_mt_raw = (
            st_entry["mt_curr"]
            if (st_entry and st_entry["has_staged_mt"] and st_entry["mt_curr"] is not None)
            else orig_tags.get("MOVEMENTTOTAL")
        )
        cur_mt = cur_mt_raw if (cur_mt_raw is not None and str(cur_mt_raw).strip() != "") else None
        groups[(aid, strip_accents_lower(work))].append(
            {
                "fid": fid,
                "aid": aid,
                "work": work,
                "mn": mn,
                "mt": mt,
                "cur_mt": cur_mt,
                "st_entry": st_entry,
                "orig": orig,
                "has_cwp": cwp is not None,
            }
        )

    fixed_count = 0
    touched_albums: set[int] = set()
    for (aid, _wkey), items in groups.items():
        mns = [it["mn"] for it in items if it["mn"] is not None]
        if not mns:
            continue
        mts = [it["mt"] for it in items if it["mt"] is not None]
        has_violation = any(it["mn"] is not None and it["mt"] is not None and it["mn"] > it["mt"] for it in items)
        inconsistent_mt = len(set(mts)) > 1
        partial_mt = bool(mts) and any(it["mn"] is not None and it["mt"] is None for it in items)
        if not (has_violation or inconsistent_mt or partial_mt):
            continue

        true_total = max(max(mns), len(items))
        for it in items:
            if it["mn"] is None or it["mt"] == true_total:
                continue
            fid = it["fid"]
            st_entry = it["st_entry"]
            orig = it["orig"]
            reason = f"Rule 6 split-work MOVEMENTTOTAL guard ({it['mt']} -> {true_total}) across full work '{it['work']}'"
            if st_entry and st_entry["has_staged_mt"]:
                prop_conn.execute(
                    """
                    UPDATE proposed_file_tags
                    SET proposed_value = ?, change_reason = ?
                    WHERE source_file_id = ? AND tag_key = 'MOVEMENTTOTAL' AND reviewer_override IS NULL
                    """,
                    (str(true_total), reason, fid),
                )
                fixed_count += 1
            else:
                meta = st_entry if st_entry is not None else orig
                if meta is None:
                    continue
                if st_entry is not None:
                    t_cont = st_entry["target_container"]
                else:
                    _, t_cont = classify_file_rollout(meta["audio_format"], meta.get("codec"))
                r_phase = (
                    st_entry["rollout_phase"]
                    if st_entry is not None
                    else classify_file_rollout(meta["audio_format"], meta.get("codec"))[0]
                )
                t_field = resolve_target_field("MOVEMENTTOTAL", t_cont)
                cur_mt = it["cur_mt"]
                action = "replace" if cur_mt else "add"
                prop_conn.execute(
                    """
                    INSERT OR REPLACE INTO proposed_file_tags (
                        source_file_id, source_album_id, rel_path, abs_path, file_size, mtime_ns,
                        audio_format, rollout_phase, target_container, target_field,
                        tag_key, action, current_value, proposed_value, change_reason,
                        source_provenance, confidence, requires_review, review_decision
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'MOVEMENTTOTAL', ?, ?, ?, ?, 'classical_movement_total_guard', 0.96, 1, 'pending')
                    """,
                    (
                        fid,
                        aid,
                        meta["rel_path"],
                        meta["abs_path"],
                        meta["file_size"],
                        meta["mtime_ns"],
                        meta["audio_format"],
                        r_phase,
                        t_cont,
                        t_field,
                        action,
                        cur_mt,
                        str(true_total),
                        reason,
                    ),
                )
                fixed_count += 1
                touched_albums.add(aid)

            if it["has_cwp"]:
                prop_conn.execute(
                    "UPDATE classical_work_part_issues SET proposed_movement_total = ? WHERE source_file_id = ?",
                    (true_total, fid),
                )

    if touched_albums:
        has_albums = prop_conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='proposed_albums'"
        ).fetchone()
        if has_albums:
            for aid in touched_albums:
                cnt = prop_conn.execute(
                    "SELECT COUNT(*) FROM proposed_file_tags WHERE source_album_id = ?",
                    (aid,),
                ).fetchone()[0]
                prop_conn.execute(
                    "UPDATE proposed_albums SET proposed_tag_change_count = ? WHERE source_album_id = ?",
                    (cnt, aid),
                )
    return fixed_count


# ---------- Wave 1 & 2 Reusable Per-Work Classical Normalizer ----------

_POLISH_CAT_RE = re.compile(
    r"\b(BWV|KV|K\.?|D\.?|Op\.?|Hob\.?|RV|HWV|S\.?|WoO|Sz\.?|BB|B\.?|L\.?|CD|FP|TrV|TH\.?|TWV|M\.?|KK|Wq\.?|Z\.?|Anh\.?)\s*"
    r"(\d+[a-z]?(?:\s*(?:No\.?|/|#)\s*\d+)?)",
    re.I,
)
_POLISH_STRICT_CAT_RE = re.compile(
    r"\b("
    r"(?:BWV|HWV|TrV|TWV|TH|FP|RV|BB|WoO)\s*\d+[a-z]?"
    r"|(?:Op|KV|Hob|Sz)\.\s*(?:\d+[a-z]?|posth\.)"
    r"|(?:K|D|M|B|S|L)\.\s*\d+[a-z]?"
    r")\b",
    re.I,
)
_POLISH_EDITION_NOISE_RE = re.compile(
    r"(?:\s*\((?:Recorded\s+[^()]{4,40}|(?:\d{4}\s+)?Remastered(?:\s+Version)?|Live(?:\s+In\s+[^()]+)?|Mono|Stereo)\)"
    r"|\s+-\s*Remastered)\s*",
    re.I,
)
_POLISH_RECORDED_DATE_RE = re.compile(
    r"\(\s*Recorded\s+(?:(January|February|March|April|May|June|July|August|September|October|November|December)\s+(\d{1,2}),\s*(\d{4})|(\d{4}))\s*\)",
    re.I,
)
_POLISH_LIVE_TAG_RE = re.compile(r"\(\s*(Live(?:\s+In\s+[^()]+)?)\s*\)", re.I)
_POLISH_QUALIFIER_PAREN_RE = re.compile(
    r"\(\s*((?:Arr\.?|Arranged|Ed\.?|Edited|Transcr\.?|Orch\.?|Written\s+for|Version\s+for)\b[^()]*)\)",
    re.I,
)
_POLISH_QUALIFIER_DASH_RE = re.compile(
    r"\s*[-–—]\s*(Arr\.\s+by\s+[^:]+?)(?=\s*:)",
    re.I,
)
_POLISH_TRAILING_ATTACCA_RE = re.compile(
    r"(?:\s*[-–—]\s*\(?\s*attac[ck]?a\s*[-–—]?\s*\)?\s*[:?]?|\s*\(\s*attac[ck]?a\s*[-–—]?\s*\)\s*[:?]?)\s*$",
    re.I,
)
_POLISH_TRAILING_BARE_DASH_RE = re.compile(r"\s*[-–—]\s*$")
_POLISH_SONGS_LEAK_RE = re.compile(
    r"^\d+\.\s*\(\d+\),\s*(Op\.?\s*\d+)\s*[-–—]\s*(No\.?\s*(\d+)\b.*)$",
    re.I,
)
_POLISH_SCHEHERAZADE_PART_RE = re.compile(
    r"^(?:\d+\.\s*)?Symphonische\s+Suite\s+Op\.?\s*35\s*\(\s*(\d+)\.\s*Satz:\s*(.+)\)\s*$",
    re.I,
)
_POLISH_CREDIT_PART_RE = re.compile(
    r"^(?:\d+\.\s*|No\.?\s*\d+[\.,:\s]*)?(?:Revised|Edited|Arranged|Transcribed|Orchestrated)\s+by\s+(.+?)\s*$",
    re.I,
)
_POLISH_BAROQUE_MVT_RE = re.compile(
    r"\b(Sinfonia|Allemande|Courante|Corrente|Sarabande|Rondeaux|Rondeau|Capriccio|Gigue|Air|"
    r"Menuet|Minuet|Bourr[eé]e|Bour[eé]e|Gavotte|Passepied|Pr[eé]lude|Prelude|Fuga|Fugue|Siciliana|Siciliano)\b",
    re.I,
)
_POLISH_PRELUDE_OP28_RE = re.compile(
    r"^Pr[eé]lude\s+Op\.?\s*28\s+No\.?\s*(\d{1,2})\s+in\s+(.+)$",
    re.I,
)
_POLISH_HYPHEN_SEP_RE = re.compile(
    r"(?:\s+[-–—]\s+|(?<=\S)[-–—]\s+(?=(?:[IVX]{1,6}\.\s|\d{1,2}\.\s|No\.?\s*\d+\b)))"
)
_POLISH_SPACE_MVT_RE = re.compile(r"\s+((?:[IVX]{1,5}[a-z]?|\d{1,2})\.\s+\S.*)$")
_POLISH_TIGHT_COLON_RE = re.compile(r"\S:(?=[A-Za-z0-9IVX])")
_POLISH_QUOTED_NICK_RE = re.compile(r'(?<!From\s)"([^"]{2,45})"')
_POLISH_SINGLE_NICK_RE = re.compile(r"(?:(?<=^)|(?<=[\s,]))'([^']{2,35})'(?=$|[\s,\-–—:])")
_POLISH_MONTH_NUM: dict[str, str] = {
    "january": "01",
    "february": "02",
    "march": "03",
    "april": "04",
    "may": "05",
    "june": "06",
    "july": "07",
    "august": "08",
    "september": "09",
    "october": "10",
    "november": "11",
    "december": "12",
}
_POLISH_MVT_START_RE = re.compile(
    r"^(?:(?:[IVX]{1,5}[a-z]?|\d{1,2})\.\s+|No\.?\s*\d+[\.,:\s]|Scene\s+\d|Tableau\s+[IVX]|Part\s+\d)",
    re.I,
)
_POLISH_TYPO_FIXES: tuple[tuple[str, str], ...] = (
    ("Andantino simplice", "Andantino semplice"),
    ("Latenbande", "Lautenbande"),
    ("Tockne Blumen", "Trockne Blumen"),
    ("Andant amoroso", "Andante amoroso"),
    ("vorzugtragen", "vorgetragen"),
    ("Stark and markirt", "Stark und markiert"),
    ("Jesus bleibet meine Freude", "Jesu bleibet meine Freude"),
    ("Im Angang", "Im Anfang"),
    ("Inferma nostri corporis", "Infirma nostri corporis"),
    ("Tempo di Bourree", "Tempo di Bourrée"),
    ("Bourée", "Bourrée"),
    ("Estaciónes porteñas", "Estaciones porteñas"),
)
_POLISH_BAD_ACCENTS: frozenset[str] = frozenset({"anciénne", "estaciónes"})
_POLISH_NUM_MONTH: dict[str, str] = {
    "01": "January",
    "02": "February",
    "03": "March",
    "04": "April",
    "05": "May",
    "06": "June",
    "07": "July",
    "08": "August",
    "09": "September",
    "10": "October",
    "11": "November",
    "12": "December",
}
_POLISH_ARRANGER_CANON: dict[str, str] = {
    "popov": "Nicolai Popov",
    "ottensamer": "Andreas Ottensamer",
    "kocian": "Jaroslav Kocián",
    "auer": "Leopold Auer",
    "catherine": "Georges Catherine",
    "kreisler": "Fritz Kreisler",
    "webern": "Anton Webern",
    "debussy": "Claude Debussy",
    "claude debussy": "Claude Debussy",
    "milone": "Julian Milone",
    "hubert": "Eduardo Hubert",
    "carli": "José Carli",
    "runge": "Eckart Runge",
    "ammon": "Jacques Ammon",
    "hammon": "Jacques Ammon",
    "storlokken": "Jarle Storløkken",
    "medaglia": "Júlio Medaglia",
    "brouwer": "Leo Brouwer",
    "gupta": "Rolf Gupta",
    "desyatnikov": "Leonid Desyatnikov",
    "szeryng": "Henryk Szeryng",
    "henryk szeryng": "Henryk Szeryng",
}
_POLISH_ARRANGER_CLAUSE_RE = re.compile(
    r"(?:[\(\[]\s*(?:Arr\.?|Arranged|Orch\.?|Orchestrated|Transcr\.?|Transcribed|Ed\.?|Edited|Rev\.?|Revised)"
    r"(?:\s+by)?\s+([^\)\]]+?)\s*[\)\]]"
    r"|[-–—]\s*(?:Arr\.?|Orch\.?|Transcr\.?)\s+by\s+([^:]+?)(?=\s*:|$))",
    re.I,
)
_POLISH_LIVE_LOC_RE = re.compile(r"^Live\s+In\s+([A-Za-zÀ-ÿ\s.\-]+?)\s*/\s*(\d{4})$", re.I)
_POLISH_BRACKET_LIVE_RE = re.compile(r"\[\s*Live\s*\]", re.I)
_POLISH_DOUBLED_MVT_PREFIX_RE = re.compile(r"^(\d+)\.\s+\1[,\.]\s+(.+)$")
_NICKNAME_SYNONYM_GROUPS: tuple[frozenset[str], ...] = (
    frozenset({"harp study", "aeolian harp"}),
    frozenset({"butterfly", "butterfly wings"}),
    frozenset({"pathetique", "pathétique"}),
    frozenset({"funeral march", "march funebre", "marche funebre"}),
    frozenset({"les adieux"}),
    frozenset({"raindrop", "raindrop prelude"}),
    frozenset({"black key", "black keys"}),
    frozenset({"moonlight", "moonlight sonata"}),
    frozenset({"pastoral", "pastorale"}),
    frozenset({"grand sonata", "grande sonate"}),
    frozenset({"hunt", "the hunt"}),
    frozenset({"a therese", "for therese", "a thérèse"}),
)
_POLISH_VOCAL_WORK_RE = re.compile(
    r"\b(opera|zauberfl[oö]te|aida|carmen|figaro|don\s+giovanni|tosca|boh[eè]me|traviata|"
    r"rigoletto|requiem|messiah|oratorio|cantata|passion|mass\b|lieder|song\s+cycle)\b",
    re.I,
)
_POLISH_CLASSICAL_FORM_RE = re.compile(
    r"\b(symphon|sonata|concerto|quartet|quintet|trio|suite|partita|mass|requiem|"
    r"variations|pr[eé]ludes|[eé]tudes|nocturnes|mazurkas|impromptus|op\.|bwv|k\.|d\.)\b",
    re.I,
)


def _clean_classical_ws(val: str | None) -> str | None:
    if val is None:
        return None
    s = unicodedata.normalize("NFC", str(val).replace("\xa0", " "))
    s = re.sub(r"\s{2,}", " ", s).strip()
    s = re.sub(r"\s+\)", ")", s)
    return s or None


def _strip_edition_noise(val: str | None) -> str | None:
    if not val:
        return val
    s = _clean_classical_ws(val) or ""
    prev = None
    while prev != s:
        prev = s
        s = _POLISH_EDITION_NOISE_RE.sub(" ", s)
        s = re.sub(r"\s{2,}", " ", s).strip()
        s = re.sub(r"\s+\)", ")", s)
    return s or None


def _clean_part_trailing(val: str | None) -> str | None:
    if not val:
        return val
    s = _clean_classical_ws(val) or ""
    has_attacca = bool(_POLISH_TRAILING_ATTACCA_RE.search(s))
    if has_attacca:
        base = _POLISH_TRAILING_ATTACCA_RE.sub("", s).strip()
        base = _POLISH_TRAILING_BARE_DASH_RE.sub("", base).strip()
        s = f"{base} - attacca" if base else "attacca"
    else:
        prev = None
        while prev != s:
            prev = s
            s = _POLISH_TRAILING_BARE_DASH_RE.sub("", s).strip()
    s = re.sub(r"\battaca\b", "attacca", s, flags=re.I)
    return s or None


def _polish_cat_tokens(s: str | None) -> set[str]:
    out: set[str] = set()
    for m in _POLISH_CAT_RE.finditer(s or ""):
        pref = re.sub(r"\.", "", m.group(1)).upper()
        if pref == "KV":
            pref = "K"
        num = re.sub(r"no\.?", "/", re.sub(r"\s+", "", m.group(2)).lower())
        out.add(f"{pref}:{num}")
    return out


def _extract_recorded_iso_date(text: str | None) -> str | None:
    if not text:
        return None
    m = _POLISH_RECORDED_DATE_RE.search(text)
    if not m:
        return None
    if m.group(1) and m.group(2) and m.group(3):
        mon = _POLISH_MONTH_NUM.get(m.group(1).lower())
        if mon:
            return f"{m.group(3)}-{mon}-{int(m.group(2)):02d}"
    if m.group(4):
        return m.group(4)
    return None


def _extract_live_tag(text: str | None) -> str | None:
    if not text:
        return None
    m = _POLISH_LIVE_TAG_RE.search(text)
    return _clean_classical_ws(m.group(1)) if m else None


def _extract_live_location_and_year(live_tag: str | None) -> tuple[str | None, str | None]:
    if not live_tag:
        return None, None
    m = _POLISH_LIVE_LOC_RE.match(live_tag.strip())
    if not m:
        return None, None
    return _clean_classical_ws(m.group(1)), m.group(2)


def _format_recorded_disc_subtitle(iso_date: str) -> str | None:
    m = re.match(r"^(\d{4})-(\d{2})-(\d{2})$", iso_date.strip())
    if not m:
        return None
    mon = _POLISH_NUM_MONTH.get(m.group(2))
    if not mon:
        return None
    return f"Recorded {mon} {int(m.group(3))}, {m.group(1)}"


def _extract_named_arrangers(text: str | None) -> list[str]:
    """Extract verified canonical arranger/orchestrator/transcriber names from explicit title clauses."""
    if not text:
        return []
    out: list[str] = []
    for m in _POLISH_ARRANGER_CLAUSE_RE.finditer(text):
        raw_clause = (m.group(1) or m.group(2) or "").strip()
        if not raw_clause:
            continue
        # Strip trailing 'for <instruments>' / '(1929)' / ', 1929'
        raw_names = re.split(r"\s+for\s+", raw_clause, maxsplit=1, flags=re.I)[0].strip()
        raw_names = re.sub(r"\s*(?:\(\d{4}\)|,\s*\d{4})\s*$", "", raw_names).strip()
        if not raw_names or raw_names.lower().startswith("for "):
            continue
        for part in re.split(r"\s*(?:&|and|,|/)\s*", raw_names):
            cand = _clean_classical_ws(part) or ""
            if not cand:
                continue
            key = strip_accents_lower(cand)
            canon = _POLISH_ARRANGER_CANON.get(key)
            if canon and canon not in out:
                out.append(canon)
    return out


def _extract_title_work_and_movement(title: str, composer: str | None = None) -> tuple[str, str]:
    """Split a classical TITLE into (work_prefix, movement_text) without dropping colons inside movements."""
    s = _strip_edition_noise(title) or title
    comp_last = strip_accents_lower(composer).split()[-1] if strip_accents_lower(composer) else ""
    comp_full = strip_accents_lower(composer)
    # Strip leading 'Composer: ...' or 'Composer - ...'
    if comp_last:
        if ": " in s:
            lhs_c, rhs_c = s.split(": ", 1)
            ln = strip_accents_lower(lhs_c)
            if ln == comp_full or ln == comp_last or ln.endswith(" " + comp_last):
                s = rhs_c.strip()
        if " - " in s:
            lhs_c, rhs_c = s.split(" - ", 1)
            ln = strip_accents_lower(lhs_c)
            if ln == comp_full or ln == comp_last or ln.endswith(" " + comp_last):
                s = rhs_c.strip()

    # Priority 1: ' - <movement_marker>' (e.g. 'Concerto... - III. Finale: Allegro molto')
    # Skip if LHS already ends with a space-separated Roman movement (e.g. '... IV. Sarabande - IVa. Les agréments...')
    for m_dash in re.finditer(r"\s+[-–—]\s+", s):
        rhs = s[m_dash.end() :].strip()
        lhs = s[: m_dash.start()].strip()
        if _POLISH_MVT_START_RE.match(rhs) and not _POLISH_SPACE_MVT_RE.search(lhs):
            return lhs, (_clean_part_trailing(rhs) or rhs)

    # Priority 2: ': ' (or tight ':') OUTSIDE parentheses (never split inside '(Les Augures: Danses...)')
    colon_pos = -1
    depth = 0
    for idx_c, ch in enumerate(s):
        if ch in "([":
            depth += 1
        elif ch in ")]" and depth > 0:
            depth -= 1
        elif depth == 0 and s[idx_c : idx_c + 2] == ": ":
            colon_pos = idx_c
            break
    if colon_pos != -1:
        lhs, rhs = s[:colon_pos].strip(), s[colon_pos + 2 :].strip()
        if " - " in rhs and _POLISH_MVT_START_RE.match(rhs.split(" - ", 1)[1].strip()):
            sub_l, sub_r = rhs.split(" - ", 1)
            return f"{lhs}: {sub_l.strip()}", (_clean_part_trailing(sub_r.strip()) or sub_r.strip())
        return lhs, (_clean_part_trailing(rhs) or rhs)
    m_tc = _POLISH_TIGHT_COLON_RE.search(s)
    if m_tc:
        cpos = s.find(":", m_tc.start())
        # ensure outside parens
        if s[:cpos].count("(") == s[:cpos].count(")"):
            return s[:cpos].strip(), (_clean_part_trailing(s[cpos + 1 :].strip()) or s[cpos + 1 :].strip())

    # Priority 3: ' / Scene N - ...'
    m_sc = re.search(r"\s*/\s*(Scene\s+\d+\b.*)$", s, re.I)
    if m_sc:
        return s[: m_sc.start()].strip(), (_clean_part_trailing(m_sc.group(1).strip()) or m_sc.group(1).strip())

    # Priority 4: '(unfinished) Andante - Adagio' (before plain ' - ' so 'Andante - Adagio' isn't split!)
    m_unf = re.search(r"(\(unfinished\))\s+(.+)$", s, re.I)
    if m_unf:
        return s[: m_unf.end(1)].strip(), (_clean_part_trailing(m_unf.group(2).strip()) or m_unf.group(2).strip())

    # Priority 5: space-only movement marker BEFORE plain ' - ' (e.g. 'Symphony No. 7 ... III. Presto - Assai meno presto')
    m_sp = _POLISH_SPACE_MVT_RE.search(s)
    if m_sp and (" - " not in s[: m_sp.start()]):
        return s[: m_sp.start()].strip(), (_clean_part_trailing(m_sp.group(1).strip()) or m_sp.group(1).strip())

    # Priority 6: plain ' - '
    if " - " in s:
        lhs, rhs = s.split(" - ", 1)
        return lhs.strip(), (_clean_part_trailing(rhs.strip()) or rhs.strip())

    if m_sp:
        return s[: m_sp.start()].strip(), (_clean_part_trailing(m_sp.group(1).strip()) or m_sp.group(1).strip())

    return "", (_clean_part_trailing(s) or s)


def _extract_title_movement_text(title: str, composer: str | None = None) -> str:
    _, mvt = _extract_title_work_and_movement(title, composer)
    return mvt


def _restore_diacritics_from_title(text: str | None, title: str | None) -> str | None:
    """Restore genuine diacritics from TITLE onto ASCII-stripped twin words in WORK/PART."""
    if not text or not title:
        return text
    title_accented: dict[str, str] = {}
    for w in re.findall(r"[^\W\d_]+", title, re.U):
        if len(w) >= 4 and any(ord(c) > 127 for c in w) and "ß" not in w and w.lower() not in _POLISH_BAD_ACCENTS:
            title_accented.setdefault(strip_accents_lower(w), w)
    if not title_accented:
        return text

    def _repl(m: re.Match[str]) -> str:
        word = m.group(0)
        if len(word) < 4 or any(ord(c) > 127 for c in word):
            return word
        acc = title_accented.get(word.lower())
        if not acc:
            return word
        if word[0].isupper() and acc[0].islower():
            return acc[0].upper() + acc[1:]
        if word[0].islower() and acc[0].isupper():
            return acc[0].lower() + acc[1:]
        return acc

    return re.sub(r"[^\W\d_]+", _repl, text, flags=re.U)


def _fix_known_classical_typos(work: str | None, part: str | None, title: str | None) -> tuple[str | None, str | None, bool]:
    changed = False
    nw, np = work, part
    for old_s, new_s in _POLISH_TYPO_FIXES:
        if nw and old_s in nw:
            nw = nw.replace(old_s, new_s)
            changed = True
        if np and old_s in np:
            np = np.replace(old_s, new_s)
            changed = True
    if nw:
        nw2 = re.sub(r"\bNo\.\s*(\d+)in\b", r"No. \1 in", nw)
        nw2 = re.sub(r"\s+,", ",", nw2)
        if nw2 != nw:
            nw = nw2
            changed = True
    if np:
        np2 = re.sub(r"\s+([,!?])", r"\1", np)
        if title and "Drammatico" in title and re.search(r"\bDramatico\b", np2):
            np2 = re.sub(r"\bDramatico\b", "Drammatico", np2)
        if np2 != np:
            np = np2
            changed = True
    if title:
        nw_d = _restore_diacritics_from_title(nw, title)
        np_d = _restore_diacritics_from_title(np, title)
        if nw_d != nw or np_d != np:
            nw, np = nw_d, np_d
            changed = True
    return nw, np, changed


def _extract_missing_qualifiers(
    orig_title: str | None,
    work: str | None,
    part: str | None,
    composer: str | None = None,
) -> tuple[list[str], list[str]]:
    """Extract arrangement/edition/dedication/version qualifiers present in TITLE but absent from WORK/PART."""
    if not orig_title or not work:
        return [], []
    work_prefix, _ = _extract_title_work_and_movement(orig_title, composer)
    sep_boundary = len(work_prefix) if work_prefix else len(orig_title)
    existing_norm = strip_accents_lower(f"{work} {part or ''}")
    work_quals: list[str] = []
    tail_quals: list[str] = []

    def _is_missing(qtext: str) -> bool:
        toks = [t for t in re.findall(r"[a-z0-9]+", strip_accents_lower(qtext)) if len(t) >= 3 and t not in {"for", "and", "the", "with", "arr", "version"}]
        return bool(toks) and any(t not in existing_norm for t in toks)

    for m in _POLISH_QUALIFIER_PAREN_RE.finditer(orig_title):
        q_inner = _clean_classical_ws(m.group(1)) or ""
        if not q_inner or not _is_missing(q_inner):
            continue
        q_fmt = f"({q_inner})"
        if m.start() < sep_boundary and m.end() <= len(orig_title) - 3:
            if q_fmt not in work_quals:
                work_quals.append(q_fmt)
        else:
            if q_fmt not in tail_quals:
                tail_quals.append(q_fmt)

    for m in _POLISH_QUALIFIER_DASH_RE.finditer(orig_title):
        q_inner = _clean_classical_ws(m.group(1)) or ""
        if not q_inner or not _is_missing(q_inner):
            continue
        # Avoid nested parens like '(Arr. by Webern for orch. (1929))' -> '(Arr. by Webern for orch., 1929)'
        q_clean = re.sub(r"\s*\((\d{4})\)\s*$", r", \1", q_inner)
        q_fmt = f"({q_clean})"
        if q_fmt not in work_quals:
            work_quals.append(q_fmt)

    return work_quals, tail_quals


def _enrich_work_from_title(
    work: str,
    title_work_prefix: str,
    *,
    has_subtitle: bool = False,
) -> tuple[str, str | None, list[str]]:
    """Preserve missing catalog IDs, key signatures, and essential instrumentation/subtitles from TITLE onto WORK."""
    if not work or not title_work_prefix:
        return work, None, []
    nw = work
    extra_section: str | None = None
    reasons: list[str] = []

    # 1. Missing strict catalog IDs (Op., BWV, TrV, M., B., TH, HWV, etc.)
    existing_cats = _polish_cat_tokens(nw)
    existing_bases = {t.split("/", 1)[0] for t in existing_cats}
    added_cats: list[str] = []
    for m in _POLISH_STRICT_CAT_RE.finditer(title_work_prefix):
        raw_cat = _clean_classical_ws(m.group(1)) or ""
        # Normalize 'Op.54' -> 'Op. 54', 'BWV248' -> 'BWV 248'
        norm_cat = re.sub(r"^(Op|KV|Hob|Sz|K|D|M|B|S|L)\.(\S)", r"\1. \2", raw_cat)
        norm_cat = re.sub(r"^(BWV|HWV|TrV|TWV|TH|FP|RV|BB|WoO)(\d)", r"\1 \2", norm_cat)
        toks = _polish_cat_tokens(norm_cat)
        if toks and not any(t in existing_cats or t in existing_bases for t in toks):
            added_cats.append(norm_cat)
            existing_cats |= toks
            existing_bases |= {t.split("/", 1)[0] for t in toks}
    if added_cats:
        nw = f"{nw}, {', '.join(added_cats)}"
        reasons.append("preserved catalog ID from TITLE in WORK")

    # 2. Missing key signature when WORK has no key and SUBTITLE doesn't already carry it
    if not has_subtitle and not re.search(
        r"\b(?:in\s+[A-G](?:[-\s]*(?:flat|sharp))?(?:\s+(?:major|minor))?|en\s+(?:do|r[eé]|mi|fa|sol|la|si)\b)",
        nw,
        re.I,
    ):
        m_en_key = re.search(r"\b(in\s+[A-G](?:[-\s]*(?:flat|sharp))?\s+(?:major|minor))\b", title_work_prefix, re.I)
        m_fr_key = re.search(r"\b(en\s+(?:do|r[eé]|mi|fa|sol|la|si)(?:\s+(?:b[eé]mol|di[eè]se))?\s+(?:majeur|mineur))\b", title_work_prefix, re.I)
        if m_en_key and re.search(r"\b(?:Sonata|Concerto|Symphony|Quartet|Quintet|Trio|Suite)\b", nw, re.I):
            key_s = re.sub(r"\b(Major|Minor)\b", lambda mo: mo.group(1).lower(), m_en_key.group(1))
            if re.search(r",?\s*Op\.\s*\d+", nw):
                nw = re.sub(r",?\s*(Op\.\s*\d+)", f" {key_s}, \\1", nw, count=1)
            else:
                nw = f"{nw} {key_s}"
            reasons.append("preserved key signature from TITLE in WORK")
        elif m_fr_key:
            key_s = m_fr_key.group(1).lower()
            if re.search(r",\s*M\.\s*\d+", nw):
                nw = re.sub(r"(,\s*M\.\s*\d+)", f" {key_s}\\1", nw, count=1)
            else:
                nw = f"{nw} {key_s}"
            reasons.append("preserved key signature from TITLE in WORK")

    # 3. Preserve specific vital instrumentation/title metadata & align known Roon canonical composition titles
    # 3a. Shostakovich Piano Concertos Nos. 1 & 2 (match Roon canonical compositions)
    if re.search(r"for\s+piano,\s*trumpet\s*(?:&|and)\s*strings", title_work_prefix, re.I) and (
        re.search(r"\bNo\.?\s*1\b", nw) or re.match(r"^Concerto\s+for\s+piano,\s*trumpet\s*(?:&|and)\s*strings$", nw, re.I)
    ):
        nw = "Piano Concerto No. 1, for piano, trumpet & strings, in C minor, Op. 35"
        reasons.append("aligned Shostakovich Op. 35 WORK with Roon canonical composition")
    elif re.match(r"^Concerto\s+for\s+Piano\s+and\s+Orchestra\s+No\.\s*2\s+in\s+F\s+Major(?:,\s*Op\.\s*102)?$", nw, re.I) and re.search(r"\bOp\.?\s*102\b", title_work_prefix, re.I):
        nw = "Piano Concerto No. 2 in F major, Op. 102"
        reasons.append("aligned Shostakovich Op. 102 WORK with Roon canonical composition")
    # 3b. Poulenc Concerto for 2 Pianos in D minor, FP 61
    if re.match(r"^Concerto\s+for\s+Two\s+Pianos\s+and\s+Orchestra\s+in\s+D\s+Minor$", nw, re.I):
        nw = "Concerto for 2 pianos & orchestra in D minor, FP 61"
        reasons.append("aligned Poulenc FP 61 WORK with Roon canonical composition")
    # 3c. Handel HWV 437 ('Suite No. 4 ... for Harpsichord')
    if re.match(r"^Suite\s+in\s+D\s+minor,\s*HWV\s*437$", nw, re.I) and re.search(r"Suite\s+No\.\s*4\b.*Harpsichord", title_work_prefix, re.I):
        nw = "Suite No. 4 in D minor for Harpsichord, HWV 437"
        reasons.append("preserved suite number/instrumentation from TITLE in WORK")
    # 3d. Webern Op. 5 ('5 Movements for String Quartet, Op. 5 (Arr. by Webern for orch., 1929)')
    if re.match(r"^5\s+Movements,\s*Op\.\s*5$", nw, re.I) and re.search(r"for\s+String\s+Quartet", title_work_prefix, re.I):
        if re.search(r"Arr\.\s+by\s+Webern\s+for\s+orch\.", title_work_prefix, re.I):
            nw = "5 Movements for String Quartet, Op. 5 (Arr. by Webern for orch., 1929)"
            reasons.append("preserved instrumentation and orchestral arrangement from TITLE in WORK")
        else:
            nw = "5 Movements for String Quartet, Op. 5"
            reasons.append("preserved instrumentation from TITLE in WORK")
    # 3e. Shostakovich Op. 41a ('Podrugi')
    if re.match(r"^Girl\s+Friends\s+Op\.\s*41a\s*-\s*Preludes$", nw, re.I) and "podrugi" in title_work_prefix.lower():
        nw = "Preludes from Podrugi (The Girlfriends), Op. 41a"
        reasons.append("preserved original Russian work title from TITLE in WORK")
    # 3f. Bach Christmas Oratorio BWV 248 Pt. 2
    m_pt = re.search(r"\bPt\.\s*(\d+)\b", title_work_prefix, re.I)
    if m_pt and "christmas oratorio" in nw.lower():
        extra_section = f"Part {m_pt.group(1)}"
    # 3g. Missing Piano Sonata number on WORK when TITLE has 'Piano Sonata No. N' (e.g. Pollini CD59 Opp. 101 & 106)
    if re.match(r"^Piano\s+Sonata\s+in\s+[A-G]", nw, re.I):
        m_sn = re.search(r"\bPiano\s+Sonata\s+no\.?\s*(\d{1,2})\b", title_work_prefix, re.I)
        if m_sn:
            nw = re.sub(r"^(Piano\s+Sonata)\s+(in\s+)", rf"\1 No. {m_sn.group(1)} \2", nw, count=1, flags=re.I)
            reasons.append("preserved sonata number from TITLE in WORK")

    return nw, extra_section, reasons


def _norm_cmp_tokens(s: str) -> list[str]:
    return re.findall(r"[a-z0-9]+", strip_accents_lower(s))


def _enrich_truncated_part_from_title(
    part: str | None,
    title_mvt: str | None,
    work: str | None,
    orig_title: str | None,
) -> tuple[str | None, str | None, list[str]]:
    """Enrich truncated PART from TITLE when PART is a shortened stub of TITLE's movement text.

    Returns (new_part, extra_title_subtitle, reasons).
    """
    if not part or not title_mvt:
        return part, None, []
    reasons: list[str] = []
    extra_title_subtitle: str | None = None

    # Special lossless guard for 4647342 Pictures at an Exhibition (user requested Roon long part titles; preserve Track 12 bundled movement & Track 13 Baba-Yaga)
    if re.match(r"^\d+\.\s+Movement\s+[IVX]+,", part) or (work and "kartinki" in work.lower()):
        if "catacombae" in part.lower() and "cum mortuis in lingua mortua" in title_mvt.lower() and "cum mortuis" not in part.lower():
            return f"{part} - Cum mortuis in lingua mortua", None, ["preserved bundled movement from TITLE in PART"]
        if "hut on fowl" in part.lower() and "baba-yaga" in title_mvt.lower() and "baba-yaga" not in part.lower():
            return f"{part} (Baba-Yaga)", None, ["preserved subtitle (Baba-Yaga) from TITLE in PART"]
        return part, None, []

    # Strip trailing arrangement/edition parentheticals from title_mvt before comparing (those stay on TITLE)
    clean_tm = _POLISH_QUALIFIER_PAREN_RE.sub("", title_mvt).strip()
    clean_tm = _clean_part_trailing(clean_tm) or clean_tm
    _, bare_tm = _strip_leading_mvt_marker(clean_tm)
    lead_p, bare_p = _strip_leading_mvt_marker(part)

    # Preserve leading prefix style of PART (e.g. '3.', 'No. 3', or bare)
    def _reapply_lead(new_bare: str) -> str:
        m_ar = re.match(r"^(\d+\.\s+)", part)
        if m_ar:
            return f"{m_ar.group(1)}{new_bare}"
        m_no = re.match(r"^(No\.?\s*\d+[\.,:]?\s+)", part, re.I)
        if m_no:
            return f"{m_no.group(1)}{new_bare}"
        return new_bare

    # Special case: Stravinsky Le Sacre du printemps bilingual French subtitle & Lento/Largo & Augurs of Spring
    if work and "sacre du printemps" in work.lower():
        np = part
        if bare_p.endswith("Introduction") and re.search(r"Introduction\s*[-–—]\s*(Lento|Largo)\b", bare_tm, re.I):
            m_t = re.search(r"Introduction\s*[-–—]\s*(Lento|Largo)\b", bare_tm, re.I)
            np = f"{part} – {m_t.group(1)}"
            reasons.append("preserved tempo from TITLE in PART")
        elif "Dances of the Young Girls" in part and "Augurs of Spring" in bare_tm and "augurs" not in part.lower():
            np = part.replace("Dances of the Young Girls", "The Augurs of Spring – Dances of the Young Girls")
            reasons.append("preserved movement title from TITLE in PART")
        # Extract trailing French parenthetical subtitle like '(Les Augures Printaniers: Danses des Adolescentes)'
        m_fr = re.search(r"(\((?:Les\s+|Jeu[x]?\s+|Rondes\s+|Cort[eè]ge\s+|Adoration\s+|Danse\s+|Cercles\s+|Glorification\s+|Evocation\s+|Action\s+)[^()]*(?:\([^()]*\))?[^()]*\))\s*$", bare_tm)
        if m_fr:
            extra_title_subtitle = m_fr.group(1)
        return np, extra_title_subtitle, reasons

    # Special case: Mahler Symphony No. 8 Part 1 distinct movement subtitles ('I'/'II', 'Da gaudiorum praemia')
    if work and "symphony no. 8" in work.lower():
        if part.rstrip().endswith('"Infirma nostri corporis"'):
            m_rm = re.search(r"\bInfirma\s+nostri\s+corporis\s+(I{1,2})\b", bare_tm)
            if m_rm:
                return f"{part} {m_rm.group(1)}", None, ["preserved section number from TITLE in PART"]
        if part.rstrip().endswith('"Veni, creator spiritus"') and "da gaudiorum praemia" in bare_tm.lower():
            return f'{part} – "Da gaudiorum praemia"', None, ["preserved incipit from TITLE in PART"]

    # Special case: Bach BWV 147 ('No. 10, Jesu bleibet meine Freude')
    if work and "bwv 147" in work.lower() and orig_title and re.search(r"\bNo\.\s*10\b", orig_title) and not re.match(r"^(?:10\.|No\.\s*10)", part):
        return f"No. 10, {part}", None, ["preserved movement number from TITLE in PART"]

    # Special case: Strauss Salome Scene 4
    if work and "salome" in work.lower() and re.search(r"Scene\s+4\b", title_mvt, re.I) and "scene" not in part.lower():
        return "Scene 4: Salome's Dance of the Seven Veils", None, ["preserved scene number from TITLE in PART"]

    # Special case: Debussy Book I No. 10 'La cathédrale engloutie' tempo 'Profondément calme'
    if (
        work
        and "préludes" in work.lower()
        and "cathédrale engloutie" in part.lower()
        and orig_title
        and re.search(r":\s*Profondément calme\s*$", orig_title, re.I)
        and "profondément calme" not in part.lower()
    ):
        return f"{part}. Profondément calme", None, ["preserved tempo marking from TITLE in PART"]

    # Special case: Mahler Sym. 7 Mvt 5 & Beethoven Op. 109 Mvt 3 (partial tempo phrase omitted)
    if "rondo - finale" in bare_p.lower() and "allegro moderato ma energico" in bare_tm.lower() and "energico" not in bare_p.lower():
        return part.replace("(Allegro ordinario)", "(Allegro ordinario - Allegro moderato ma energico)"), None, ["preserved tempo marking from TITLE in PART"]
    if "gesangvoll" in bare_p.lower() and "(molto cantabile ed espressivo)" in bare_p.lower() and "andante molto cantabile" in bare_tm.lower() and "andante" not in bare_p.lower():
        return part.replace("(Molto cantabile ed espressivo)", "(Andante molto cantabile ed espressivo)"), None, ["preserved tempo marking from TITLE in PART"]

    # General prefix / suffix / token-subset truncation recovery
    p_toks = _norm_cmp_tokens(bare_p)
    t_toks = _norm_cmp_tokens(bare_tm)
    if not p_toks or not t_toks or len(t_toks) <= len(p_toks):
        return part, None, []

    # Never expand when TITLE movement still has unsplit work text or is a Baroque combined-dance pair ('Menuet I - VI. Bourrée II')
    if re.search(r"\s+-\s+[IVX]+\.\s+(?:Menuet|Bourr[eé]e|Gavotte)\b", bare_tm, re.I):
        return part, None, []
    work_toks = set(_norm_cmp_tokens(work or ""))
    # Normalize '- IVa. Les agréments...' -> '- Les agréments...'
    clean_bare_tm = re.sub(r"(\s+[-–—]\s+)[IVX]{1,4}[a-z]?\.\s+", r"\1", bare_tm)
    clean_bare_tm = _clean_part_trailing(clean_bare_tm) or clean_bare_tm

    # 1. Prefix truncation: bare_tm starts with bare_p tokens and adds >= 1 meaningful word
    # Never let prefix truncation pull in quoted nicknames (handled cleanly by _inject_missing_nickname)
    if t_toks[: len(p_toks)] == p_toks and not _POLISH_SINGLE_NICK_RE.search(clean_bare_tm) and not _POLISH_QUOTED_NICK_RE.search(clean_bare_tm):
        extra = [t for t in t_toks[len(p_toks) :] if t not in {"i", "ii", "iii", "iv", "iva", "no"} and t not in work_toks]
        if extra:
            return _reapply_lead(clean_bare_tm), None, ["preserved fuller movement tempo/title from TITLE in PART"]

    # 2. Suffix truncation: bare_tm ends with bare_p tokens and prepends a short program title / tempo (<= 4 words, not work/section/preposition)
    if t_toks[-len(p_toks) :] == p_toks:
        prefix_toks = t_toks[: -len(p_toks)]
        stop_pref = {"in", "on", "of", "the", "a", "an", "for", "no", "nr"}
        sec_pref = {"book", "part", "pt", "livre", "act", "scene"}
        if (
            1 <= len(prefix_toks) <= 4
            and prefix_toks[0] not in sec_pref
            and any(t not in stop_pref for t in prefix_toks)
            and not any(t in work_toks for t in prefix_toks if len(t) >= 4)
        ):
            return _reapply_lead(clean_bare_tm), None, ["preserved leading movement title/tempo from TITLE in PART"]

    # 3. Token-subset truncation (e.g. 'Allegro Brio/Presto' -> 'Allegro brio - Presto - Allegretto poco moderato - Allegro con brio - Presto')
    p_sig = [t for t in p_toks if len(t) >= 3]
    if (
        p_sig
        and not _POLISH_SINGLE_NICK_RE.search(clean_bare_tm)
        and all(t in t_toks for t in p_sig)
        and len(t_toks) >= len(p_toks) + 3
    ):
        # Ensure first token matches so we don't accidentally replace unrelated wordings
        if p_toks[0] == t_toks[0]:
            return _reapply_lead(clean_bare_tm), None, ["preserved fuller movement tempo/title from TITLE in PART"]

    return part, None, []


def _strip_leading_mvt_marker(text: str) -> tuple[str | None, str]:
    s = (text or "").strip()
    m = re.match(r"^(?:([IVX]{1,5}[a-z]?)|(\d{1,2}))\.\s+(.+)$", s)
    if m:
        return (m.group(1) or m.group(2), m.group(3).strip())
    m_no = re.match(r"^(No\.?\s*\d+[\.,:]?)\s+(.+)$", s, re.I)
    if m_no:
        return (m_no.group(1), m_no.group(2).strip())
    return (None, s)


def _nickname_already_present(nick: str, target_text: str) -> bool:
    nn = strip_accents_lower(nick)
    tn = strip_accents_lower(target_text)
    if not nn:
        return True
    if nn in tn:
        return True
    for grp in _NICKNAME_SYNONYM_GROUPS:
        if nn in grp and any(syn in tn for syn in grp):
            return True
    return False


def _inject_missing_nickname(title: str, work: str, part: str | None) -> tuple[str, str | None, bool]:
    """Preserve double- or single-quoted nickname from TITLE onto WORK or PART if missing from both."""
    if not title or not work or ('"' not in title and "'" not in title):
        return work, part, False
    if _POLISH_VOCAL_WORK_RE.search(work):
        return work, part, False
    combined = f"{work} {part or ''}"
    # Determine separator position in TITLE so we know whether nickname belongs to WORK or PART
    sep_pos = len(title)
    m_h = _POLISH_HYPHEN_SEP_RE.search(title)
    if m_h:
        sep_pos = min(sep_pos, m_h.start())
    elif ": " in title:
        sep_pos = min(sep_pos, title.find(": "))
    else:
        m_sp = _POLISH_SPACE_MVT_RE.search(title)
        if m_sp:
            sep_pos = min(sep_pos, m_sp.start())

    changed = False
    new_work, new_part = work, part
    # Collect double-quoted nicknames first; check single-quoted only if target has no quoted nickname yet
    candidates: list[tuple[int, str, bool]] = []
    for m in _POLISH_QUOTED_NICK_RE.finditer(title):
        before = title[max(0, m.start() - 10) : m.start()]
        if re.search(r"\bfrom\s+$", before, re.I):
            continue
        candidates.append((m.start(), m.group(1).strip(), False))
    for m in _POLISH_SINGLE_NICK_RE.finditer(title):
        nick_s = m.group(1).strip()
        # Skip typos / film references / non-nicknames
        if nick_s.lower() in {"carwheel"}:
            continue
        candidates.append((m.start(), nick_s, True))

    for pos, nick, is_single in candidates:
        if not nick or len(nick.split()) > 3 or _nickname_already_present(nick, combined):
            continue
        if new_part and SequenceMatcher(None, strip_accents_lower(nick), strip_accents_lower(new_part)).ratio() >= 0.50:
            continue
        if pos < sep_pos:
            if is_single and '"' in new_work:
                continue
            new_work = f'{new_work} "{nick}"'
            combined = f"{new_work} {new_part or ''}"
            changed = True
        elif new_part:
            if is_single and '"' in new_part:
                continue
            new_part = f'{new_part} "{nick}"'
            combined = f"{new_work} {new_part}"
            changed = True
    return new_work, new_part, changed


def _classify_polish_title_sep(
    title: str | None,
    work: str | None,
    part: str | None,
    section: str | None,
    composer: str | None,
) -> str:
    if not title or not part or not work:
        return "other"
    expected = f"{work} — {section}: {part}" if section else f"{work}: {part}"
    if title == expected:
        return "exact_work_colon_part"
    comp_last = strip_accents_lower(composer).split()[-1] if strip_accents_lower(composer) else ""
    ascii_title = unicodedata.normalize("NFKD", title).encode("ascii", "ignore").decode("ascii")
    if comp_last and re.search(rf"[-:]\s*[^:]*{re.escape(comp_last)}:\s+", ascii_title, re.I):
        return "duplicated_composer_prefix"
    has_leading_comp = False
    if ":" in title and comp_last:
        before_c = strip_accents_lower(title.split(":", 1)[0])
        if before_c == strip_accents_lower(composer) or before_c.endswith(" " + comp_last) or before_c == comp_last:
            has_leading_comp = True
    rest = title.split(":", 1)[1].strip() if has_leading_comp else title
    if _POLISH_TIGHT_COLON_RE.search(rest) and ": " not in rest:
        return "tight_colon_no_space"
    if ": " in rest:
        before_c2 = rest.split(": ", 1)[0]
        if " - " in before_c2 and not re.search(r"Arranged|Transcr|Edition|Version|\"|'", before_c2, re.I):
            return "composer_prefix_plus_hyphen" if has_leading_comp else "hyphen_work_part"
        return "composer_prefix_plus_colon" if has_leading_comp else "colon_other_wording"
    m_h = _POLISH_HYPHEN_SEP_RE.search(rest)
    if m_h:
        lhs = rest[: m_h.start()]
        if re.search(r"\s+(?:[IVX]{1,4}|IVa|\d{1,2})\.\s+\S", lhs):
            return "space_only_sep"
        return "composer_prefix_plus_hyphen" if has_leading_comp else "hyphen_work_part"
    if _POLISH_SPACE_MVT_RE.search(rest):
        return "space_only_sep"
    return "other_no_sep"


def _is_composer_or_album_work(
    work: str,
    composer: str,
    album: str,
    title: str,
    part: str | None,
    *,
    work_track_count: int = 1,
) -> bool:
    wn = strip_accents_lower(work)
    cn = strip_accents_lower(composer)
    an = strip_accents_lower(album)
    if not wn:
        return False
    # Exact match with album title on a single-track compilation entry (never on multi-movement symphonies/sonatas!)
    if (
        work_track_count == 1
        and an
        and wn == an
        and part
        and strip_accents_lower(part) == strip_accents_lower(title)
        and not _POLISH_CLASSICAL_FORM_RE.search(work)
    ):
        return True
    # Composer name written into WORK (never match East Asian works like 中阮協奏曲)
    if cn and not CJK_KANA_RE.search(work):
        w_toks = wn.split()
        c_toks = cn.split()
        if wn == cn:
            return True
        if len(w_toks) <= 4 and len(wn) >= 6:
            if wn in cn:
                return True
            # Full composer name with middle name (e.g. 'Igor Feodorovich Stravinsky' vs 'Igor Stravinsky')
            if len(c_toks) >= 2 and all(tok in w_toks for tok in c_toks) and not _POLISH_CLASSICAL_FORM_RE.search(work):
                return True
    # Misparsed multi-composer prefix ending with middle initial 'V.' (e.g. 'Katherine Kennicott Davis, Henry' + '5. Onorati...')
    if part and re.match(r"^5\.\s+", part) and ":" in title:
        before_colon = title.split(":", 1)[0]
        if re.search(r"\b[A-Z][a-z]+\s+V\.\s+[A-Z][a-z]+", before_colon) and work.strip() in before_colon and not _POLISH_CLASSICAL_FORM_RE.search(work):
            return True
    return False


# ---------- Short TITLEs for small displays ----------
#
# WORK "Violin Concerto in D major, Op. 61" + PART "2. Larghetto" -> TITLE "Beethoven: Violin Concerto op.61 - II"
# README.md ("Short Titles for Small Displays") explains the format, and its examples are run as tests.

_NOTE_NAME = r"[A-H](?:\s*-?\s*(?:flat|sharp)|[♭♯b#])?"
_CATALOG_LETTERS = r"bwv|k\.?v?|d|s|rv|hwv|fwv|bv|woo|wq|l|m|b|sz|sf"
_CATALOG_PREFIX = rf"(?:op(?:us)?|posth|hob|{_CATALOG_LETTERS})\b"
# "in D major", "in Ab" before a catalog number, "B-Dur", "en la bémol majeur", "ト長調"
MUSICAL_KEY_RE = re.compile(
    r"(?:\s*,)?\s+(?:in\s+)?[A-H](?:is|es|s)?[\s-](?:dur|moll)\b"
    rf"|(?:\s*,)?\s+in\s+{_NOTE_NAME}[\s-]*(?:major|minor|maj|min)\b\.?"
    rf"|(?:\s*,)?\s+in\s+{_NOTE_NAME}(?=\s*(?:$|[,;:(\[\"“”'-]|\.(?!\d)|{_CATALOG_PREFIX}))"
    r"|(?:\s*,)?\s+en\s+(?:ut|do|r[eé]|mi|fa|sol|la|si)(?:\s+(?:b[eé]mol|di[eè]se|b))?\s+(?:majeur|mineur)\b"
    r"|\s*[嬰変]?[ハニホヘトイロ][長短]調|\s*[降升]?[A-G][♭♯]?[大小][調调]",
    re.I,
)
_LEADING_KEY_RE = re.compile(rf"^(?:{_NOTE_NAME}[\s-]*(?:major|minor)|[A-H](?:is|es|s)?[\s-](?:dur|moll))\b\s*[.,:;–-]\s*(?=\S)", re.I)
_WORK_CATALOG_RE = re.compile(
    r"(?:\s*,)?\s*(?<![\w.])(?:"
    r"op(?:us)?\.?\s*(?:posth\.?\s*)?\d+(?:bis|ter|[a-z])?(?:\s*[/-]\s*\d+|\s*,?\s*(?:no|nr)\.?\s*\d+)?"
    rf"|(?:{_CATALOG_LETTERS})\.?\s*\d+[a-z]?"
    r"|hob\.?\s*[IVX]+[a-z]?\s*[:/]\s*\d+"
    r"|作品\s*\d+(?:\s*の\s*\d+)?"
    r")(?![\w])",
    re.I,
)
# ("Tempest"), (-Cuckoo-), 'Sonata Facile', “The Hunt”, ≪雨の歌≫
_WORK_NICKNAME_RE = re.compile(r"\(\s*[\"“'-]\s*([^\"”()]+?)\s*[\"”'-]\s*\)|(?<!\w)'([^']+)'(?!\w)|“([^”]+)”|≪([^≫]+)≫")
# "Sonata for Violin and Piano No. 2" -> "Violin Sonata No. 2"
_INSTRUMENT_WORK_RE = re.compile(
    r"^(Concerto|Sonata|Suite|Partita)\s+for\s+(Solo\s+)?"
    r"(Piano|Violin|Viola|Cello|Flute|Oboe|Clarinet|Horn|Trumpet|Organ|Keyboard)(\s+Solo)?"
    rf"(?:\s+(?:and|&)\s+(?:Orchestra|Piano))?(?=\s*(?:$|No\b|\"|,?\s*{_CATALOG_PREFIX}))",
    re.I,
)
# Says how a collection is scored, as in "Songs without Words (6) for piano, Book 1"
_WORK_SCORING_RE = re.compile(
    r"\s*\(\d+\)(?=\s|$)|(?:,\s*(?:song cycle|suite))?,?\s+for\s+(?:voice\s+(?:&|and)\s+piano|piano|keyboard)\b"
    r"(?!\s*(?:\)|&|and\b|duo|duet|trio|four|left|right|\d))",
    re.I,
)
# Movements of these works are usually named after a tempo, so their number says enough
_NUMBERED_MOVEMENT_WORK_RE = re.compile(
    r"symphon|sinfoni|sonat|concert(?!\s+suite)|konzert|quartet|quintet|sextet|septet|octet|\btrio\b"
    r"|協奏曲|协奏曲|交響曲|交响曲|ソナタ|奏鳴曲|奏鸣曲|[三四五六七八]重奏",
    re.I,
)
_ROMAN_BY_INT = {v: k for k, v in ROMAN_MAP.items() if v <= 12}
# "(Live)" or "(Arr. Busoni)" tells two recordings apart, so it stays
_VERSION_WORDS = r"\blive\b|\barr|\bbearb|\bversion"
# Who a shared surname means without initials. Nobody owns "Strauss"
_SURNAME_OWNERS = {
    "Bach": "Johann Sebastian Bach",
    "Couperin": "François Couperin",
    "Haydn": "Joseph Haydn",
    "Mozart": "Wolfgang Amadeus Mozart",
    "Scarlatti": "Domenico Scarlatti",
    "Schumann": "Robert Schumann",
    "Strauss": "",
}
_DOUBLE_SURNAMES = ("Vaughan Williams", "Barrios Mangoré")


def _tidy_short_text(text: str) -> str:
    """Clean up the brackets, commas, and dashes that are left after parts of a name were removed."""
    text = re.sub(r"\(\s*\)|\[\s*\]", "", text)
    text = re.sub(r"\s+([,;:])", r"\1", text)
    text = re.sub(r"([,;:])(?:\s*[,;:])+", r"\1", text)
    text = re.sub(r",\s*(?=\")", " ", text)
    text = re.sub(r"[\s,]+No\.\s*$", "", text)  # a movement number was split off WORK
    return " ".join(text.split()).strip(" ,;:-–—")


def _composer_surname(name: str) -> str:
    """Return a surname, with initials if it usually means someone else: "Bach", but "C.P.E. Bach"."""
    name = canonicalize_composer_token(name) or ""
    if CJK_KANA_RE.search(name):
        return name
    if "," in name:
        last, first = (x.strip() for x in name.split(",", 1))
        name = canonicalize_composer_token(f"{first} {last}") or ""
    for double in _DOUBLE_SURNAMES:
        if name.endswith(double):
            return double
    words = name.split()
    suffix = f" {words.pop()}" if len(words) > 2 and words[-1] in ("I", "II", "III", "Jr.", "Sr.") else ""
    if len(words) < 2:
        return name
    surname = words[-1]
    if _SURNAME_OWNERS.get(surname, name) not in (name, f"J. S. {surname}", f"J.S. {surname}"):
        initials = "".join(f"{w[0]}." for w in re.split(r"[\s.-]+", " ".join(words[:-1])) if w)
        return f"{initials} {surname}{suffix}"
    return surname + suffix


def short_composer_name(composer: str | None) -> str:
    """Return the surnames of up to two composers, such as "Beethoven" or "Bach/Busoni"."""
    names = [n.strip() for n in re.split(r"[;/]|\s+&\s+", composer or "") if n.strip()]
    if len(names) == 1 and "," in names[0]:
        parts = [n.strip() for n in names[0].split(",")]
        if all(" " in n for n in parts):  # "Pyotr Tchaikovsky, Felix Mendelssohn", but not "Bach, Johann Sebastian"
            names = parts
    surnames = dedup_preserve([s for s in map(_composer_surname, names[:2]) if s])
    if len(surnames) == 1 and len(surnames[0]) == 2 and not CJK_KANA_RE.search(surnames[0]):
        return names[0]  # "He" alone does not look like a name
    return "/".join(surnames)


def _without_composer_prefix(text: str, composer: str | None) -> str:
    """Remove "J.S. Bach: " from the start of a title or work if it means the same composer as COMPOSER."""
    prefix = re.match(r"^\s*([^:]{2,40}):\s*(?=\S)", text)
    if prefix and short_composer_name(prefix.group(1)) == short_composer_name(composer):
        return text[prefix.end():]
    return text


def short_work_name(work: str, composer: str | None = None) -> str:
    """Shorten a WORK for display: no key, then number, catalog number, and nickname.

    'Symphony #6 In F, Op. 68, "Pastoral"' becomes 'Symphony 6 op.68 "Pastoral"'.
    """
    text = _without_composer_prefix(short_work_spelling(work), composer)
    for name in filter(None, short_composer_name(composer).split("/")):
        surname = re.escape(name.split(". ")[-1])
        text = re.sub(rf"^{surname}\s+(?=\w)|(?<=\w)\s+{surname}$", "", text, flags=re.I)

    text = re.sub(r'^"([^"]+)"', r"\1", text)  # a quoted name at the start is the work, not its nickname
    text = _WORK_NICKNAME_RE.sub(lambda m: f' "{next(g for g in m.groups() if g)}"', text)
    text = re.sub(r'"([^"]+)"', lambda m: f'"{m.group(1).strip(" ,")}"', text)
    text = MUSICAL_KEY_RE.sub("", text)

    def instrument_first(m: re.Match[str]) -> str:
        form, solo_before, instrument, solo_after = m.groups()
        # Unlike suites and partitas, sonatas usually have an accompaniment
        solo = "Solo " if form.lower() == "sonata" and (solo_before or solo_after) else ""
        return f"{solo}{instrument.capitalize()} {form.capitalize()}"

    text = _INSTRUMENT_WORK_RE.sub(instrument_first, text)
    if not _NUMBERED_MOVEMENT_WORK_RE.search(text):
        text = _WORK_SCORING_RE.sub("", text)

    catalog = _WORK_CATALOG_RE.search(text)
    label = ""
    if catalog:
        label = re.sub(r"^op(?:us)?\.?\s*", "op.", catalog.group(0).strip(" ,"), flags=re.I)
        label = re.sub(r"[\s,]+(?:no|nr)\.?\s*(?=\d)", " no.", label, flags=re.I)
        before, after = text[: catalog.start()].rstrip(" ,"), text[catalog.end():]
        nickname = re.search(r',?\s"[^"]+"$', before)
        if nickname:
            before, after = before[: nickname.start()], f"{nickname.group(0).lstrip(',')} {after}"
        # Other catalogs, as in "K. 280 (K. 189e)", add nothing here
        after = re.sub(r"\(\s*[A-Za-z]{1,4}\.?\s*[A-Z]?\d[^()]*\)", "", after)
        text = f"{before} \0 {_WORK_CATALOG_RE.sub('', after)}"  # \0 protects "no." in the label
    text = re.sub(r"\bNo\.\s*(\d+)\.?(?!\d)", r"\1", text, flags=re.I)
    return _tidy_short_text(text.replace("\0", label))


def short_work_spelling(work: str) -> str:
    """Return WORK with uniform numbering, so spelling variants of one work are not taken for two works."""
    return re.sub(r"(?:#|\b(?:no|nr)\b\.?|\bn°)\s*(?=\d)", "No. ", clean_unicode_text(work), flags=re.I)


def _short_movement_names(work: str, part: str) -> list[str]:
    """Return the shortest name of a movement, then its number and name.

    "2. Larghetto" is just "II" in a concerto, but "5. Der Lindenbaum" keeps its name in a song cycle.
    """
    part = clean_unicode_text(part)
    lead = re.match(r"^(\d+|[IVX]+)\s*[.)]\s*(?:[IVX]+\s*[.:]\s*)?(?=\S)", part)
    number = lead.group(1) if lead else ""
    movement = part[lead.end():] if lead else part
    if len(movement) > 40:
        # Long brackets usually hold a translation or a second tempo marking
        details = rf"\s*\((?![^()]*(?:{_VERSION_WORDS}|\d))[^()]*\)"
        movement = re.sub(details, "", movement, flags=re.I).strip() or movement
    bracketed = re.search(r"\s*\[([^\[\]]+)\]$", movement)
    if bracketed and strip_accents_lower(bracketed.group(1)) in strip_accents_lower(work):
        movement = movement[: bracketed.start()]
    movement = re.sub(r"(?<=\S)\s*[-–—,]?\s*[(\[]?\battacca\b[:.]?[)\]]?\s*$", "", movement, flags=re.I)
    without_key = _tidy_short_text(_LEADING_KEY_RE.sub("", MUSICAL_KEY_RE.sub("", movement)))
    # In "1. in E flat major", the key is the only name there is
    movement = without_key or _tidy_short_text(movement)

    full = f"{number}. {movement}" if number else movement
    if not number or not _NUMBERED_MOVEMENT_WORK_RE.search(work):
        return [full]
    short = _ROMAN_BY_INT.get(int(number), number) if number.isdigit() else number
    joined = re.findall(r"[;/–-]\s*([IVX]+)\s*\.", movement)  # "III. Allegro; IV. Finale"
    if joined:
        short += f"-{joined[-1]}"
    version = re.search(rf"\s*\([^()]*(?:{_VERSION_WORDS})[^()]*\)", movement, re.I)
    if version:
        short += version.group(0)
    return [short, full]


def short_title_variants(
    work: str, part: str, section: str | None, composer: str | None
) -> list[tuple[str, list[str]]]:
    """Return (work name, titles) pairs, shortest first, to choose from if the shortest title is not unique."""
    surname = short_composer_name(composer)
    variants = []
    for name in dedup_preserve([short_work_name(work, composer), clean_unicode_text(work)]):
        start = name if not surname or name.startswith(surname) else f"{surname}: {name}"
        if section:
            start += f", {clean_unicode_text(section)}"
        variants.append((name, [f"{start} - {movement}" for movement in _short_movement_names(work, part)]))
    return variants


def short_title(work: str, part: str, section: str | None, composer: str | None) -> str:
    """Return the shortest TITLE for a movement, such as "Beethoven: Violin Concerto op.61 - II"."""
    return short_title_variants(work, part, section, composer)[0][1][0]


def is_short_title(title: str | None, work: str | None, part: str | None, section: str | None) -> bool:
    """Return whether `title` was made by this tool, so that other rules leave it alone."""
    if not (title and work and part):
        return False
    # Trust the composer in the title, because COMPOSER may have been respelled since
    composer = title.split(": ", 1)[0]
    return any(title in titles for _, titles in short_title_variants(work, part, section, composer))


def _title_detail_is_kept(title: str, *kept: str | None) -> bool:
    """Return whether every word and number of `title` is also in the `kept` tags."""
    def words(text: str) -> set[str]:
        found = set()
        for word in strip_accents_lower(re.sub(r"(?<=[A-Za-z])(?=\d)", " ", text)).split():
            roman = ROMAN_MAP.get(word.upper())
            found.add(str(roman) if roman else str(int(word)) if word.isdecimal() else word)
        return found

    return words(title) <= words(" ".join(k for k in kept if k))


def _names_a_movement(tags: dict[str, str | None]) -> bool:
    """Return whether COMPOSER, WORK, and PART are good enough to make a title from."""
    work, part, title, composer = (tags.get(k) or "" for k in ("WORK", "PART", "TITLE", "COMPOSER"))
    if not (work and part and title and short_composer_name(composer)):
        return False
    if canonicalize_composer_token(work) in ALL_CLASSICAL_COMPOSERS.values() or _title_detail_is_kept(work, composer):
        return False  # WORK is just a composer
    plain_work = strip_accents_lower(work)
    if plain_work == strip_accents_lower(tags.get("ALBUM") or "") and plain_work not in strip_accents_lower(title):
        return False  # WORK was probably guessed from the album name
    bare_work, bare_part = (strip_accents_lower(MUSICAL_KEY_RE.sub("", v)) for v in (work, part))
    for surname in short_composer_name(composer).split("/"):
        bare_work = bare_work.removesuffix(f" {strip_accents_lower(surname)}")
    return bare_work not in bare_part and bare_part not in bare_work  # otherwise PART just repeats WORK


def _choose_short_titles(tracks: dict[int, dict[str, str | None]]) -> dict[int, str]:
    """Return the shortest title for each track of an album folder that still tells works and movements apart."""
    variants = {
        fid: short_title_variants(t["WORK"], t["PART"], t.get("SECTION"), t.get("COMPOSER"))
        for fid, t in tracks.items()
    }
    works_by_name: dict[str, set[str]] = defaultdict(set)
    for fid, options in variants.items():
        for name, _ in options:
            works_by_name[name].add(strip_accents_lower(short_work_spelling(tracks[fid]["WORK"])))
    titles = {
        fid: next((t for name, t in options if len(works_by_name[name]) == 1), options[-1][1])
        for fid, options in variants.items()
    }
    shortest = Counter(t[0] for t in titles.values())
    # Two tracks of one movement need its name as well
    return {fid: t[0] if shortest[t[0]] == 1 else t[-1] for fid, t in titles.items()}


def stage_short_titles(prop_conn: sqlite3.Connection, orig_conn: sqlite3.Connection) -> dict[str, int]:
    """Stage a short TITLE for tracks whose WORK and PART hold the full names.

    Roon shows WORK and PART, but most other players show only TITLE and cut it off. Tracks are left alone
    if their TITLE has details that WORK and PART lack, or if the short form would not be unique.
    """
    keys = ("TITLE", "WORK", "PART", "SECTION", "COMPOSER", "ALBUM")
    local: dict[int, dict[str, str]] = defaultdict(dict)
    for fid, key, value in orig_conn.execute(
        "SELECT file_id, UPPER(normalized_key), value_text FROM file_tags WHERE is_foreign = 0 ORDER BY tag_order"
    ):
        if key in keys and value:
            local[fid].setdefault(key, value)
    proposed: dict[int, dict[str, str | None]] = {}
    for fid, key, value in prop_conn.execute(
        "SELECT source_file_id, tag_key, CASE WHEN action = 'remove_noise' THEN NULL ELSE proposed_value END "
        "FROM proposed_file_tags"
    ):
        if key in keys:
            proposed.setdefault(fid, dict(local[fid]))[key] = value

    stats = {"tags_staged": 0, "kept_for_detail": 0, "kept_for_uniqueness": 0}
    for aid, dir_path in prop_conn.execute("SELECT source_album_id, dir_path FROM proposed_albums").fetchall():
        files = orig_conn.execute(
            "SELECT id, rel_path, abs_path, file_size, mtime_ns, audio_format, codec FROM files "
            "WHERE is_audio = 1 AND dir_path = ? ORDER BY rel_path",
            (dir_path,),
        ).fetchall()
        album = {f[0]: proposed.get(f[0], local[f[0]]) for f in files}
        tracks = {}
        for fid, t in album.items():
            if not _names_a_movement(t):
                continue
            title, work, part, section, composer = (t.get(k) for k in ("TITLE", "WORK", "PART", "SECTION", "COMPOSER"))
            if is_short_title(title, work, part, section) or _title_detail_is_kept(
                _without_composer_prefix(title, composer), work, part, section, composer
            ):
                tracks[fid] = t
            else:
                stats["kept_for_detail"] += 1
        chosen = _choose_short_titles(tracks)
        title_counts = Counter(chosen.get(fid) or t.get("TITLE") for fid, t in album.items())

        for fid, rel_path, abs_path, file_size, mtime_ns, audio_format, codec in files:
            new_title = chosen.get(fid)
            if not new_title:
                continue
            if title_counts[new_title] > 1:
                stats["kept_for_uniqueness"] += 1
                continue
            prop_conn.execute(
                "DELETE FROM proposed_file_tags WHERE source_file_id = ? AND tag_key = 'TITLE'", (fid,)
            )
            current = local[fid].get("TITLE")
            if new_title == current:
                continue
            phase, container = classify_file_rollout(audio_format, codec)
            prop_conn.execute(
                """
                INSERT INTO proposed_file_tags (
                    source_file_id, source_album_id, rel_path, abs_path, file_size, mtime_ns,
                    audio_format, rollout_phase, target_container, target_field,
                    tag_key, action, current_value, proposed_value, change_reason,
                    source_provenance, confidence, requires_review, review_decision
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'TITLE', ?, ?, ?, ?, 'short_titles', 0.9, 1, 'pending')
                """,
                (
                    fid, aid, rel_path, abs_path, file_size, mtime_ns, audio_format or "", phase, container,
                    resolve_target_field("TITLE", container), "update" if current else "add", current, new_title,
                    "Short TITLE for small displays. Approve it together with WORK and PART, which keep the full names",
                ),
            )
            stats["tags_staged"] += 1
        prop_conn.execute(
            "UPDATE proposed_albums SET proposed_tag_change_count = "
            "(SELECT COUNT(*) FROM proposed_file_tags WHERE source_album_id = ?) WHERE source_album_id = ?",
            (aid, aid),
        )
    return stats


def _polish_classical_works_in_staging(
    prop_conn: sqlite3.Connection,
    orig_conn: sqlite3.Connection,
    *,
    preserve_nicknames: bool = True,
) -> dict[str, int]:
    """Reusable Wave 1 & 2 per-work classical tag normalizer over staged proposals.

    Repairs high-impact Roon grouping defects and standardizes classical fields:
      - Unifies within-disc split WORK strings (case, language, bare-prefix, catalog match)
      - Repairs composer/album names mistakenly stored in WORK
      - Unwraps leaked opus/suite prefixes and repairs truncated/credit-corrupted/shifted PARTs
      - Consolidates fragmented 1-track Chopin Op. 28 Prélude works and truncated WORKs
      - Cleans NBSP, double spaces, recording/remaster/live suffixes, and trailing dashes/attacca
      - Preserves quoted nicknames from TITLE onto WORK/PART (when `preserve_nicknames=True`)
      - Normalizes hyphen, space-only, tight-colon, and duplicated-prefix TITLEs to `WORK: PART`
      - Keeps dual-compatible GROUPING, MOVEMENTNAME, MOVEMENTNUMBER, and MOVEMENTTOTAL in sync
    """
    albums = prop_conn.execute(
        "SELECT source_album_id, dir_path, local_album, proposed_album FROM proposed_albums ORDER BY source_album_id"
    ).fetchall()
    if not albums:
        return {"files_touched": 0, "tags_staged": 0, "albums_touched": 0}

    # Preload current on-disk tags and file metadata from orig_conn
    files_by_dir: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for r in orig_conn.execute(
        """
        SELECT id, dir_path, rel_path, abs_path, filename, file_size, mtime_ns, audio_format, codec
        FROM files
        WHERE is_audio = 1
        ORDER BY rel_path
        """
    ):
        files_by_dir[r[1]].append(
            {
                "id": r[0],
                "dir_path": r[1],
                "rel_path": r[2],
                "abs_path": r[3],
                "filename": r[4],
                "file_size": r[5],
                "mtime_ns": r[6],
                "audio_format": r[7] or "",
                "codec": r[8],
            }
        )

    orig_tags_by_fid: dict[int, dict[str, str]] = defaultdict(dict)
    orig_multival_by_fid: dict[int, dict[str, list[str]]] = defaultdict(lambda: defaultdict(list))
    for r in orig_conn.execute(
        "SELECT file_id, normalized_key, value_text FROM file_tags WHERE is_foreign = 0 ORDER BY tag_order"
    ):
        nk = (r[1] or "").lower()
        if r[2] is not None:
            orig_multival_by_fid[r[0]][nk].append(r[2])
            if nk not in orig_tags_by_fid[r[0]]:
                orig_tags_by_fid[r[0]][nk] = r[2]

    staged_by_fid: dict[int, dict[str, tuple[str, str | None]]] = defaultdict(dict)
    for r in prop_conn.execute(
        "SELECT source_file_id, tag_key, action, COALESCE(reviewer_override, proposed_value) FROM proposed_file_tags"
    ):
        staged_by_fid[r[0]][r[1].upper()] = (r[2], r[3])

    def _effective_tag(fid: int, key: str) -> str | None:
        uk = key.upper()
        st = staged_by_fid.get(fid, {}).get(uk)
        if st is not None:
            act, val = st
            return None if act == "remove_noise" else val
        return orig_tags_by_fid.get(fid, {}).get(key.lower())

    def _stage_polish_op(
        fmeta: dict[str, Any],
        aid: int,
        tag_key: str,
        new_val: str | None,
        reason: str,
        *,
        remove: bool = False,
    ) -> bool:
        uk = tag_key.upper()
        orig_v = orig_tags_by_fid.get(fmeta["id"], {}).get(tag_key.lower())
        if remove:
            if orig_v is None:
                # If an earlier pass staged an add, remove that staged row instead
                if uk in staged_by_fid.get(fmeta["id"], {}):
                    prop_conn.execute(
                        "DELETE FROM proposed_file_tags WHERE source_file_id = ? AND tag_key = ?",
                        (fmeta["id"], uk),
                    )
                    staged_by_fid[fmeta["id"]].pop(uk, None)
                return False
            action = "remove_noise"
            prop_v = None
        else:
            if new_val is None or new_val == orig_v:
                return False
            action = "update" if orig_v is not None else "add"
            prop_v = new_val

        r_phase, t_cont = classify_file_rollout(fmeta["audio_format"], fmeta.get("codec"))
        t_field = resolve_target_field(uk, t_cont)
        prop_conn.execute(
            """
            INSERT OR REPLACE INTO proposed_file_tags (
                source_file_id, source_album_id, rel_path, abs_path, file_size, mtime_ns,
                audio_format, rollout_phase, target_container, target_field,
                tag_key, action, current_value, proposed_value, change_reason,
                source_provenance, confidence, requires_review, review_decision
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'classical_work_polish', 0.96, 1, 'pending')
            """,
            (
                fmeta["id"],
                aid,
                fmeta["rel_path"],
                fmeta["abs_path"],
                fmeta["file_size"],
                fmeta["mtime_ns"],
                fmeta["audio_format"],
                r_phase,
                t_cont,
                t_field,
                uk,
                action,
                orig_v,
                prop_v,
                reason,
            ),
        )
        staged_by_fid[fmeta["id"]][uk] = (action, prop_v)
        return True

    files_touched: set[int] = set()
    albums_touched: set[int] = set()
    tags_staged = 0

    for alb_row in albums:
        aid, dp, local_alb, prop_alb = alb_row[0], alb_row[1], alb_row[2], alb_row[3]
        flist = files_by_dir.get(dp) or []
        if not flist:
            continue

        # Sort numerically by (disc, track, filename)
        def _sort_k(fm: dict[str, Any]) -> tuple[int, int, str]:
            ds = _effective_tag(fm["id"], "DISCNUMBER") or "1"
            ts = _effective_tag(fm["id"], "TRACKNUMBER") or "0"
            d_i = _parse_leading_int(ds) or 1
            t_i = _parse_leading_int(ts) or 0
            return (d_i, t_i, fm["filename"])

        ordered = sorted(flist, key=_sort_k)
        records: list[dict[str, Any]] = []
        for fm in ordered:
            fid = fm["id"]
            work = _effective_tag(fid, "WORK")
            part = _effective_tag(fid, "PART")
            section = _effective_tag(fid, "SECTION")
            title = _effective_tag(fid, "TITLE")
            composer = _effective_tag(fid, "COMPOSER") or ""
            album = prop_alb or local_alb or _effective_tag(fid, "ALBUM") or ""
            mvt_num = _effective_tag(fid, "MOVEMENTNUMBER")
            mvt_tot = _effective_tag(fid, "MOVEMENTTOTAL")
            mvt_name = _effective_tag(fid, "MOVEMENTNAME")
            grouping = _effective_tag(fid, "GROUPING")
            subtitle = _effective_tag(fid, "SUBTITLE")
            orig_date = _effective_tag(fid, "ORIGINALDATE")
            has_short_title = is_short_title(title, work, part, section)
            if has_short_title:
                title = f"{work}: {part}"  # what the rules below expect; shortened again when staged
            orig_album_tag = _effective_tag(fid, "ALBUM")
            orig_artists = list(orig_multival_by_fid.get(fid, {}).get("artist", []))
            orig_rec_date = _effective_tag(fid, "RECORDINGDATE")
            orig_rec_loc = _effective_tag(fid, "RECORDINGLOCATION")
            orig_live = _effective_tag(fid, "LIVE")
            orig_discsub = _effective_tag(fid, "DISCSUBTITLE")
            disc_num = _effective_tag(fid, "DISCNUMBER")
            records.append(
                {
                    "meta": fm,
                    "fid": fid,
                    "composer": composer,
                    "album": album,
                    "orig_album_tag": orig_album_tag,
                    "new_album_tag": None,
                    "orig_artists": orig_artists,
                    "new_artist": None,
                    "subtitle": subtitle,
                    "orig_date": orig_date,
                    "orig_rec_date": orig_rec_date,
                    "orig_rec_loc": orig_rec_loc,
                    "orig_live": orig_live,
                    "orig_discsub": orig_discsub,
                    "disc_num": disc_num,
                    "orig_title": title,
                    "has_short_title": has_short_title,
                    "orig_work": work,
                    "orig_section": section,
                    "orig_part": part,
                    "title": title,
                    "work": work,
                    "section": section,
                    "part": part,
                    "mvt_num": mvt_num,
                    "mvt_tot": mvt_tot,
                    "mvt_name": mvt_name,
                    "grouping": grouping,
                    "recorded_iso_date": None,
                    "live_tag": None,
                    "is_live_flag": False,
                    "rec_location": None,
                    "disc_subtitle": None,
                    "add_arrangers": [],
                    "clear_mvt_tags": False,
                    "clear_section": False,
                    "clear_mvt_total": False,
                    "repaired": False,
                    "force_title_sync": False,
                    "reasons": [],
                }
            )

        if not any(r["work"] for r in records):
            continue

        # --- Pass 0: Album/Credit hygiene across ALL tracks in classical dirs ---
        for r in records:
            # 0a. Clean double-parenthesized ALBUM suffixes like '((Heifetz Remastered))' / '((Remastered))'
            oa = r["orig_album_tag"]
            if oa and "((" in oa and "))" in oa:
                cleaned_alb = re.sub(r"\s*\(\(([^()]+)\)\)", r" (\1)", oa).strip()
                cleaned_alb = re.sub(r"\s{2,}", " ", cleaned_alb)
                if cleaned_alb != oa:
                    r["new_album_tag"] = cleaned_alb
                    r["album"] = cleaned_alb

            # 0b. Split unsplit hyphenated conductor-orchestra ARTIST ('Igor Stravinsky-The Columbia Symphony Orchestra')
            if len(r["orig_artists"]) == 1 and r["orig_artists"][0] == "Igor Stravinsky-The Columbia Symphony Orchestra":
                r["new_artist"] = "Igor Stravinsky; Columbia Symphony Orchestra"

            # 0c. Normalize 'trad.' COMPOSER -> 'Traditional' & split comma-joined multi-composer string on Little Drummer Boy
            if r["composer"] and re.fullmatch(r"trad\.?", r["composer"].strip(), re.I):
                r["new_composer"] = "Traditional"
                r["composer"] = "Traditional"
            elif r["composer"] == "Katherine Kennicott Davis, Henry V. Onorati, Harry Simeone":
                r["new_composer"] = "Katherine Kennicott Davis; Henry V. Onorati; Harry Simeone"
                r["composer"] = r["new_composer"]

            # 0d. Extract verified named arrangers/orchestrators/transcribers from explicit title/work/part/filename clauses
            for src_txt in (r["orig_title"], r["orig_work"], r["orig_part"], r["meta"]["filename"]):
                for arr_name in _extract_named_arrangers(src_txt):
                    if arr_name not in r["add_arrangers"]:
                        r["add_arrangers"].append(arr_name)
            # Known uncredited violin-and-piano transcription: Falla's Danse Espagnole (La vida breve) -> Fritz Kreisler
            if (
                "falla" in strip_accents_lower(r["composer"])
                and r["orig_title"]
                and "danse espagnole" in strip_accents_lower(r["orig_title"])
                and "12 stradivari" in strip_accents_lower(r["album"])
                and "Fritz Kreisler" not in r["add_arrangers"]
            ):
                r["add_arrangers"].append("Fritz Kreisler")

            # 0e. Detect bracketed [Live] marker for native LIVE=1 tag (e.g. Piazzolla T02)
            if r["orig_title"] and _POLISH_BRACKET_LIVE_RE.search(r["orig_title"]):
                r["is_live_flag"] = True

        work_counts_in_disc: Counter[str] = Counter(r["work"] for r in records if r["work"])

        # --- Pass 1: Per-track structural & text hygiene ---
        for r in records:
            w, s, p, ti = r["work"], r["section"], r["part"], r["title"]
            if not w:
                continue

            # 1a. Whitespace / NBSP cleanup
            cw = _clean_classical_ws(w)
            cs = _clean_classical_ws(s)
            cp = _clean_classical_ws(p)
            cti = _clean_classical_ws(ti)
            if (cw, cs, cp, cti) != (w, s, p, ti):
                w, s, p, ti = cw, cs, cp, cti
                r["repaired"] = True
                r["reasons"].append("whitespace/NBSP cleanup")

            # 1a2. Strip doubled movement number prefix in PART (e.g. '2. 2, Andante rapsodico' -> '2. Andante rapsodico')
            if p and _POLISH_DOUBLED_MVT_PREFIX_RE.match(p):
                m_dm = _POLISH_DOUBLED_MVT_PREFIX_RE.match(p)
                p = f"{m_dm.group(1)}. {m_dm.group(2).strip()}"
                r["repaired"] = True
                r["reasons"].append("removed doubled movement number prefix in PART")

            # 1a3. Early canonicalization for Shostakovich Piano Concerto No. 1, Op. 35 (prevents within-disc work split!)
            if (
                "shostakovich" in strip_accents_lower(r["composer"])
                and w
                and (
                    re.fullmatch(r"Concerto\s+for\s+piano,\s*trumpet\s*(?:&|and)\s*strings", w, re.I)
                    or (
                        re.search(r"\bNo\.?\s*1\b", w)
                        and re.search(r"for\s+piano,\s*trumpet\s*(?:&|and)\s*strings", f"{w} {ti or ''}", re.I)
                    )
                )
            ):
                canon_sh1 = "Piano Concerto No. 1, for piano, trumpet & strings, in C minor, Op. 35"
                if w != canon_sh1:
                    w = canon_sh1
                    r["repaired"] = True
                    r["reasons"].append("aligned Shostakovich Op. 35 WORK with Roon canonical composition")

            # 1a4. Correct Liszt organ variations catalog ID (S. 179 piano prelude -> S. 673 organ variations)
            if (
                "liszt" in strip_accents_lower(r["composer"])
                and w == "Weinen, Klagen, Sorgen, Zagen, S. 179"
                and any("organ" in a.lower() for a in r["orig_artists"])
            ):
                w = "Weinen, Klagen, Sorgen, Zagen, S. 673"
                if ti == "Weinen, Klagen, Sorgen, Zagen, S. 179":
                    ti = w
                r["repaired"] = True
                r["reasons"].append("corrected organ variations catalog number S. 179 -> S. 673")

            # 1a5. Strip trailing composer surname on standalone WORK + redundant PART (e.g. Argerich Debut Recital)
            comp_last_1a5 = strip_accents_lower(r["composer"]).split()[-1] if strip_accents_lower(r["composer"]) else ""
            if (
                w
                and p
                and comp_last_1a5
                and len(comp_last_1a5) >= 4
                and work_counts_in_disc[r["orig_work"]] == 1
                and not _POLISH_MVT_START_RE.match(p)
                and re.search(rf"\s+{re.escape(comp_last_1a5)}$", strip_accents_lower(w))
            ):
                w_base = re.sub(rf"\s+\S+$", "", w).strip()
                w_base = re.sub(r"\b(No|Op|S|M)\.(\d)", r"\1. \2", w_base)
                if SequenceMatcher(None, strip_accents_lower(w_base), strip_accents_lower(p)).ratio() >= 0.65:
                    chosen_solo = p if len(p) >= len(w_base) else w_base
                    w = chosen_solo
                    ti = chosen_solo
                    p = None
                    r["clear_mvt_tags"] = True
                    r["repaired"] = True
                    r["reasons"].append("stripped trailing composer surname from standalone WORK and removed redundant PART")

            # 1a6. Fix duplicated work title & missing dot on Brahms Op. 79 Rhapsodies ('No 1' -> 'No. 1')
            if (
                w
                and p
                and ti
                and re.match(r"^No\s+(\d+)\b", p)
                and re.search(r"Rhapsody\s+in\s+[A-G].*Rhapsody\s+in\s+[A-G]", ti, re.I)
            ):
                p = re.sub(r"^No\s+(\d+),?\s*", r"No. \1 ", p)
                r["repaired"] = True
                r["force_title_sync"] = True
                r["reasons"].append("normalized movement prefix and deduplicated repeated work in TITLE")

            # 1b. Truncated 'Moll N. ...' (Schumann Op. 54 on Pollini CD25) & garbled 'Konzert Fr'
            if w and re.match(r"^Moll\s+(\d)\.\s+(.+)$", w) and "schumann" in strip_accents_lower(r["composer"]):
                m_moll = re.match(r"^Moll\s+(\d)\.\s+(.+)$", w)
                n_str = m_moll.group(1)
                mvt_map = {
                    "1": "1. Allegro affettuoso",
                    "2": "2. Intermezzo: Andantino grazioso",
                    "3": "3. Allegro vivace",
                }
                w = "Piano Concerto in A minor, Op. 54"
                p = mvt_map.get(n_str, f"{n_str}. {m_moll.group(2).strip()}")
                r["repaired"] = True
                r["force_title_sync"] = True
                r["reasons"].append("repaired truncated Schumann concerto WORK/PART")
            elif w and re.match(r"^Konzert\s+Fr\s+Klavier\s+U\.\s*Orch\.\s*Op\.?\s*42$", w, re.I):
                w = "Piano Concerto, Op. 42"
                if "schumann" in strip_accents_lower(r["composer"]):
                    r["new_composer"] = "Arnold Schoenberg"
                    r["composer"] = "Arnold Schoenberg"
                    r["reasons"].append("fixed mistagged COMPOSER ('Robert Schumann' -> 'Arnold Schoenberg') on Op. 42")
                r["repaired"] = True
                r["force_title_sync"] = True
                r["reasons"].append("repaired garbled Schoenberg Op. 42 WORK")

            # 1b2. Strip 'trad.: ' composer prefix from standalone WORK & TITLE (e.g. 'trad.: What Child is this?')
            if w and re.match(r"^trad\.?\s*:\s*(.+)$", w, re.I) and strip_accents_lower(r["composer"]) in {"trad", "trad.", "traditional"}:
                clean_tr = re.sub(r"^trad\.?\s*:\s*", "", w, flags=re.I).strip()
                w = clean_tr
                if ti and re.match(r"^trad\.?\s*:\s*", ti, re.I):
                    ti = re.sub(r"^trad\.?\s*:\s*", "", ti, flags=re.I).strip()
                r["repaired"] = True
                r["reasons"].append("stripped 'trad.:' composer prefix from WORK/TITLE")

            # 1c. Dash-quote typo in WORK (e.g. 'Piano Sonata No.21 In C, Op.53 -"Waldstein"')
            if w and ('-"' in w or "-'" in w):
                w = re.sub(r'\s*-"([^"]+)"', r' "\1"', w)
                w = re.sub(r"\s*-'([^']+)'", r' "\1"', w)
                w = re.sub(r"\bNo\.(\d)", r"No. \1", w)
                w = re.sub(r"\bOp\.(\d)", r"Op. \1", w)
                r["repaired"] = True
                r["reasons"].append("fixed dash-quote typo in WORK")

            # 1d. Truncated bare 'Op.' at end of WORK (e.g. Horowitz Encores Schubert D 899 No. 3)
            if w and re.search(r",\s*Op\.$", w) and ti and re.search(r"Op\.\s*90\b.*No\.\s*3\b.*D\.?\s*899", ti, re.I):
                w = "4 Impromptus, Op. 90, D. 899"
                p = "No. 3 in G-Flat Major"
                r["repaired"] = True
                r["force_title_sync"] = True
                r["reasons"].append("repaired truncated 'Op.' WORK")

            # 1e. Composer or album name written into WORK
            if w and _is_composer_or_album_work(
                w,
                r["composer"],
                r["album"],
                ti or "",
                p,
                work_track_count=work_counts_in_disc[r["orig_work"]],
            ):
                # Sub-case: Stravinsky Petrouchka ('1. Petrouchka / Tableau I - ...')
                m_pet = re.match(r"^(\d+)\.\s*Petrouchka\s*/\s*(Tableau\s+[IVX]+)\s*[-–—]\s*(.+)$", p or "", re.I)
                if m_pet:
                    w = "Petrushka"
                    p = f"{m_pet.group(1)}. {m_pet.group(2)}: {m_pet.group(3).strip()}"
                    r["repaired"] = True
                    r["force_title_sync"] = True
                    r["reasons"].append("repaired composer-as-WORK on Petrushka")
                else:
                    # Standalone piece (e.g. Johann Johannsson x30, Let It Snow tracks 3,4,7,10,11,13,16)
                    clean_piece = ti or p or w
                    if ":" in clean_piece:
                        lhs_c, rhs_c = clean_piece.split(":", 1)
                        # Strip leading composer prefix when it matches WORK or composer
                        if (
                            strip_accents_lower(w) in strip_accents_lower(lhs_c)
                            or (r["composer"] and strip_accents_lower(r["composer"]) in strip_accents_lower(lhs_c))
                            or re.search(r"\bV\.\s+Onorati\b", lhs_c)
                        ):
                            clean_piece = rhs_c.strip()
                    clean_piece = _clean_classical_ws(clean_piece) or clean_piece
                    w = clean_piece
                    ti = clean_piece
                    p = None
                    s = None
                    r["clear_mvt_tags"] = True
                    r["clear_section"] = True
                    r["repaired"] = True
                    r["reasons"].append("repaired composer/album-as-WORK to standalone work")

            # 1f. Leaked opus/count prefix in PART (Blue Hour Mendelssohn Songs without Words)
            if p and s and _POLISH_SONGS_LEAK_RE.match(p):
                m_sl = _POLISH_SONGS_LEAK_RE.match(p)
                op_tok = re.sub(r"\bOp\.(\d)", r"Op. \1", m_sl.group(1))
                rest_no = m_sl.group(2).strip()
                piece_num = m_sl.group(3)
                # Normalize 'No. 6 Allegretto...' -> 'No. 6, Allegretto...'
                rest_no = re.sub(r"^(No\.?\s*\d+)\s+(?=[A-Za-zÀ-ÿ])", r"\1, ", rest_no)
                w = f"{w}, {s}, {op_tok}"
                s = None
                p = _clean_classical_ws(rest_no)
                r["mvt_num"] = piece_num
                r["clear_section"] = True
                r["clear_mvt_total"] = True
                r["repaired"] = True
                r["force_title_sync"] = True
                r["reasons"].append("unwrapped leaked opus prefix from PART")

            # 1g. Repeated suite wrapper in PART (Karajan Scheherazade)
            if p and _POLISH_SCHEHERAZADE_PART_RE.match(p):
                m_sc = _POLISH_SCHEHERAZADE_PART_RE.match(p)
                p = f"{m_sc.group(1)}. {m_sc.group(2).strip()}"
                r["mvt_num"] = m_sc.group(1)
                r["repaired"] = True
                r["force_title_sync"] = True
                r["reasons"].append("unwrapped repeated suite wrapper from PART")

            # 1h. Credit-corrupted PART ('1. Revised by Henryk Szeryng') — preserve editor in ARRANGER
            if p and _POLISH_CREDIT_PART_RE.match(p) and ti:
                m_cr = _POLISH_CREDIT_PART_RE.match(p)
                editor_name = _clean_classical_ws(m_cr.group(1)) if m_cr else None
                m_lead = re.match(r"^(\d+)\.\s+", p)
                mvt_txt = _extract_title_movement_text(ti, r["composer"])
                _, bare_mvt = _strip_leading_mvt_marker(mvt_txt)
                if bare_mvt and not _POLISH_CREDIT_PART_RE.match(bare_mvt):
                    p = f"{m_lead.group(1)}. {bare_mvt}" if m_lead else bare_mvt
                    if editor_name and editor_name not in r["add_arrangers"]:
                        r["add_arrangers"].append(editor_name)
                    r["repaired"] = True
                    r["reasons"].append("restored movement PART corrupted by editor credit")

            # 1i. Truncated ellipsis PART ('1. Allegro Ma Non ...', 'No. 1, Allegro maestoso...')
            if p and p.rstrip().endswith("...") and ti and ("..." not in ti and "…" not in ti):
                mvt_txt = _extract_title_movement_text(ti, r["composer"])
                _, bare_mvt = _strip_leading_mvt_marker(mvt_txt)
                if bare_mvt:
                    m_ar = re.match(r"^(\d+)\.\s+", p)
                    m_no = re.match(r"^(No\.?\s*\d+[\.,])\s+", p, re.I)
                    if m_ar:
                        p = f"{m_ar.group(1)}. {bare_mvt}"
                    elif m_no:
                        p = f"{m_no.group(1)} {bare_mvt}"
                    else:
                        p = bare_mvt
                    r["repaired"] = True
                    r["force_title_sync"] = True
                    r["reasons"].append("restored truncated ellipsis PART from TITLE")

            # 1j. Truncated trailing-dash PART missing tempo phrase present in TITLE (e.g. Shostakovich T2 '2. Lento - Piu Mosso -')
            if p and re.search(r"[-–—]\s*$", p) and ti:
                mvt_txt = _extract_title_movement_text(ti, r["composer"])
                _, bare_ti = _strip_leading_mvt_marker(mvt_txt)
                _, bare_p = _strip_leading_mvt_marker(_clean_part_trailing(p) or "")
                if bare_ti and bare_p and len(bare_ti) > len(bare_p) + 4 and strip_accents_lower(bare_ti).startswith(strip_accents_lower(bare_p)):
                    m_ar = re.match(r"^(\d+)\.\s+", p)
                    p = f"{m_ar.group(1)}. {bare_ti}" if m_ar else bare_ti
                    r["repaired"] = True
                    r["force_title_sync"] = True
                    r["reasons"].append("restored truncated trailing-dash PART from TITLE")

            # 1k. Preserve exact recording dates & live/venue markers before stripping edition noise from WORK/PART
            for src_txt in (ti, w, p):
                if not r["recorded_iso_date"]:
                    r["recorded_iso_date"] = _extract_recorded_iso_date(src_txt)
                if not r["live_tag"]:
                    r["live_tag"] = _extract_live_tag(src_txt)
            if r["live_tag"]:
                r["is_live_flag"] = True
                loc_s, yr_s = _extract_live_location_and_year(r["live_tag"])
                if loc_s:
                    r["rec_location"] = loc_s
                if yr_s and not r["recorded_iso_date"]:
                    r["recorded_iso_date"] = yr_s
            orig_part_had_live = bool(p and re.search(r"\(\s*Live\s*\)\s*$", p, re.I))
            is_mixed_live_album = not re.search(r"\blive\b", r["album"], re.I)
            nw = _strip_edition_noise(w)
            np = _strip_edition_noise(p)
            # Keep '(Live)' visible on PART for mixed studio/live albums so Roon's multi-part album UI doesn't hide it
            if orig_part_had_live and is_mixed_live_album and np and not re.search(r"\(\s*Live\s*\)\s*$", np, re.I):
                np = f"{np} (Live)"
            if nw != w:
                w = nw
                r["repaired"] = True
                r["reasons"].append("stripped recording/remaster/live noise from WORK")
            if np != p:
                p = np
                r["repaired"] = True
                r["reasons"].append("stripped recording/remaster/live noise from PART")

            # 1l. Strip trailing dashes / attacca / attaca typos from PART (and trailing bare dash from TITLE)
            if p:
                had_bare_dash_p = bool(_POLISH_TRAILING_BARE_DASH_RE.search(p) and not _POLISH_TRAILING_ATTACCA_RE.search(p))
                np2 = _clean_part_trailing(p)
                if np2 != p:
                    p = np2
                    r["repaired"] = True
                    r["reasons"].append("cleaned trailing dash/attacca in PART")
                    if had_bare_dash_p and ti and _POLISH_TRAILING_BARE_DASH_RE.search(ti):
                        ti = _POLISH_TRAILING_BARE_DASH_RE.sub("", ti).strip()

            # 1m. Preserve missing quoted nicknames from TITLE (when requested)
            if preserve_nicknames and ti and w:
                w_nick, p_nick, did_nick = _inject_missing_nickname(ti, w, p)
                if did_nick:
                    w, p = w_nick, p_nick
                    r["repaired"] = True
                    r["reasons"].append("preserved nickname from TITLE")

            r["work"], r["section"], r["part"], r["title"] = w, s, p, ti

        # --- Pass 2: Within-disc work grouping, shifted-PART repair & cycle consolidation ---

        # 2a. Consolidate fragmented 1-track Chopin Op. 28 Préludes (e.g. Pollini CD07)
        i = 0
        while i < len(records):
            if records[i]["work"] and _POLISH_PRELUDE_OP28_RE.match(records[i]["work"]):
                j = i
                while j < len(records) and records[j]["work"] and _POLISH_PRELUDE_OP28_RE.match(records[j]["work"]):
                    j += 1
                if j - i >= 4:
                    tot_run = j - i
                    for k_idx in range(i, j):
                        rec = records[k_idx]
                        m_p = _POLISH_PRELUDE_OP28_RE.match(rec["work"])
                        pnum = m_p.group(1)
                        key_txt = m_p.group(2).strip()
                        tempo = (rec["part"] or "").strip()
                        rec["work"] = "24 Préludes, Op. 28"
                        rec["part"] = f"No. {pnum} in {key_txt}. {tempo}" if tempo else f"No. {pnum} in {key_txt}"
                        rec["mvt_num"] = pnum
                        rec["mvt_tot"] = str(tot_run)
                        rec["repaired"] = True
                        rec["force_title_sync"] = True
                        rec["reasons"].append("consolidated fragmented Op. 28 Préludes into unified WORK")
                i = j
            else:
                i += 1

        # 2b. Fix single-track vague WORK='Preludes' with full work+tempo in PART (Yundi Li T26)
        for r in records:
            if r["work"] == "Preludes" and r["part"] and re.match(r"^(Prelude\s+in\s+[^\.]+)\.\s+(.+)$", r["part"]):
                m_pr = re.match(r"^(Prelude\s+in\s+[^\.]+)\.\s+(.+)$", r["part"])
                r["work"] = m_pr.group(1).strip()
                r["part"] = m_pr.group(2).strip()
                r["repaired"] = True
                r["force_title_sync"] = True
                r["reasons"].append("repaired vague WORK='Preludes'")

        # 2c. Enrich Gould Brahms Op. 117 PARTs with tempo from TITLE when sibling tracks carry tempo
        if any(r["work"] == "Intermezzi, Op. 117" for r in records) and any(
            (r["work"] or "").startswith("Intermezzo No.") for r in records
        ):
            for r in records:
                if r["work"] == "Intermezzi, Op. 117" and r["part"] and r["title"] and " - " in r["title"]:
                    tempo = _strip_edition_noise(r["title"].split(" - ", 1)[1].strip())
                    if tempo and strip_accents_lower(tempo) not in strip_accents_lower(r["part"]):
                        r["part"] = f"{r['part']}. {tempo}"
                        r["repaired"] = True
                        r["force_title_sync"] = True
                        r["reasons"].append("restored tempo from TITLE on Op. 117 PART")

        # 2d. Align Ysaÿe Op. 27 sonatas (all 6) to Roon's canonical 'Sonata for violin solo No. X ..., Op. 27/X'
        _YSAYE_CANON = {
            "1": "Sonata for violin solo No. 1 in G minor, Op. 27/1",
            "2": 'Sonata for violin solo No. 2 in A minor ("Obsession"), Op. 27/2',
            "3": 'Sonata for violin solo No. 3 in D minor ("Ballade"), Op. 27/3',
            "4": "Sonata for violin solo No. 4 in E minor, Op. 27/4",
            "5": "Sonata for violin solo No. 5 in G major, Op. 27/5",
            "6": "Sonata for violin solo No. 6 in E major, Op. 27/6",
        }
        has_ysaye_cycle = any(
            r["work"] and re.match(r"^Six\s+Sonatas\s+for\s+Violin\s+Solo,?\s*Op\.?\s*27\b", r["work"], re.I)
            for r in records
        )
        if has_ysaye_cycle:
            for r in records:
                if not r["work"] or not re.match(r"^Six\s+Sonatas\s+for\s+Violin\s+Solo,?\s*Op\.?\s*27\b", r["work"], re.I):
                    continue
                m_w = re.search(r":\s*Sonata\s+No\.?\s*([1-6])\b", r["work"], re.I)
                m_p = re.match(r"^Sonata\s+No\.?\s*([1-6])\b", r["part"] or "", re.I)
                if m_w and m_w.group(1) in _YSAYE_CANON:
                    r["work"] = _YSAYE_CANON[m_w.group(1)]
                    r["repaired"] = True
                    r["force_title_sync"] = True
                    r["reasons"].append("aligned Ysaÿe Op. 27 WORK with Roon canonical composition")
                elif m_p and m_p.group(1) in _YSAYE_CANON:
                    canon_w = _YSAYE_CANON[m_p.group(1)]
                    r["work"] = canon_w
                    r["title"] = canon_w
                    r["part"] = None
                    r["clear_mvt_tags"] = True
                    r["repaired"] = True
                    r["reasons"].append("aligned single-movement Ysaÿe Op. 27 sonata with Roon canonical composition")

        # 2e. Unify within-disc split WORKs (case-only, bare-prefix drop, same catalog ID, German/English split)
        def _build_runs(recs: list[dict[str, Any]]) -> list[list[dict[str, Any]]]:
            out_runs: list[list[dict[str, Any]]] = []
            for rec in recs:
                if not rec["work"]:
                    continue
                if out_runs and out_runs[-1][0]["work"] == rec["work"]:
                    out_runs[-1].append(rec)
                else:
                    out_runs.append([rec])
            return out_runs

        changed_split = True
        while changed_split:
            changed_split = False
            runs = _build_runs(records)
            for idx in range(len(runs) - 1):
                ra, rb = runs[idx], runs[idx + 1]
                wa, wb = ra[0]["work"], rb[0]["work"]
                comp_a = strip_accents_lower(ra[0]["composer"]).split()[-1] if strip_accents_lower(ra[0]["composer"]) else ""
                comp_b = strip_accents_lower(rb[0]["composer"]).split()[-1] if strip_accents_lower(rb[0]["composer"]) else ""
                if not comp_a or comp_a != comp_b:
                    continue
                if "WoO 6" in wa or "WoO 6" in wb:
                    continue
                # Never merge distinct numbered pieces in an opus (e.g., Op. 27 No. 1 vs Op. 27 No. 2)
                na = re.search(r"\bNo\.?\s*(\d+)", wa, re.I)
                nb = re.search(r"\bNo\.?\s*(\d+)", wb, re.I)
                if na and nb and na.group(1) != nb.group(1):
                    continue
                ca, cb = _polish_cat_tokens(wa), _polish_cat_tokens(wb)
                wan, wbn = strip_accents_lower(wa), strip_accents_lower(wb)

                is_case_split = wan == wbn and wa != wb
                is_prefix_split = (
                    len(wan) >= 7
                    and len(wbn) >= 7
                    and (wan.startswith(wbn) or wbn.startswith(wan))
                    and ":" not in wa
                    and ":" not in wb
                )
                is_cat_split = bool(ca and cb and (ca & cb))
                if not (is_case_split or is_prefix_split or is_cat_split):
                    continue

                # Choose canonical target between wa and wb:
                # 1. Prefer English over German ('Konzert für...' vs 'Piano Concerto...')
                a_de = bool(re.match(r"^(?:Konzert|Klaviersonate|Sinfonie)\b", wa, re.I))
                b_de = bool(re.match(r"^(?:Konzert|Klaviersonate|Sinfonie)\b", wb, re.I))
                if a_de != b_de:
                    chosen = wb if a_de else wa
                elif len(ra) != len(rb):
                    # Prefer majority run (or longer descriptive title if equal / bare-prefix)
                    if is_prefix_split and min(len(wa), len(wb)) <= 14:
                        chosen = wa if len(wa) >= len(wb) else wb
                    else:
                        chosen = wa if len(ra) > len(rb) else wb
                else:
                    chosen = wa if len(wa) >= len(wb) else wb

                # Check if there's a 3rd run matching chosen right after rb (sandwiched outlier — same language only!)
                if a_de == b_de and idx + 2 < len(runs) and runs[idx + 2][0]["work"] == wa and len(rb) == 1:
                    chosen = wa

                for rec in ra + rb:
                    if rec["work"] != chosen:
                        old_w = rec["work"]
                        rec["work"] = chosen
                        rec["repaired"] = True
                        rec["reasons"].append(f"unified within-disc split WORK ({old_w!r} -> {chosen!r})")
                        # Pollini CD34 T2 ('Préludes' -> 'Préludes (12) for piano, Book I, L. 117'): match 'No. 2, "Voiles"'
                        if (
                            old_w == "Préludes"
                            and "Book I" in chosen
                            and rec["part"]
                            and re.match(r"^Voiles\b", rec["part"])
                        ):
                            rec["part"] = 'No. 2, "Voiles"'
                changed_split = True
                break

        # Also align German WORK when sibling work on same disc was unified to English & TITLE is English (Argerich Ravel M. 83)
        # And align Debussy 'Préludes, 2e Livre' to Roon canonical 'Préludes (12) for piano, Book II, CD 131 (L. 123)'
        for run in _build_runs(records):
            w0 = run[0]["work"]
            if (
                re.match(r"^Konzert\s+für\s+Klavier\s+und\s+Orchester\s+G-dur$", w0, re.I)
                and run[0]["title"]
                and re.match(r"^Piano Concerto in G Major,\s*M\.\s*83\b", run[0]["title"])
            ):
                for rec in run:
                    rec["work"] = "Piano Concerto in G Major, M. 83"
                    rec["repaired"] = True
                    rec["reasons"].append("aligned German WORK to English TITLE on mixed-language disc")
            elif w0 == "Préludes, 2e Livre" and "debussy" in strip_accents_lower(run[0]["composer"]):
                for rec in run:
                    rec["work"] = "Préludes (12) for piano, Book II, CD 131 (L. 123)"
                    if rec["section"] and re.match(r"^Book\s+II$", rec["section"], re.I):
                        rec["section"] = None
                        rec["clear_section"] = True
                    rec["repaired"] = True
                    rec["force_title_sync"] = True
                    rec["reasons"].append("aligned Debussy Book II WORK with Roon canonical composition")

        # 2f. Shifted Baroque/Classical dance movement recovery (e.g. Argerich Bach Partita No. 2 BWV 826)
        for run in _build_runs(records):
            if len(run) < 3 or not all(rec["part"] and rec["title"] for rec in run):
                continue
            conflicts = 0
            for rec in run:
                t_mvt = _extract_title_movement_text(rec["title"])
                mt = _POLISH_BAROQUE_MVT_RE.search(t_mvt)
                mp = _POLISH_BAROQUE_MVT_RE.search(rec["part"])
                if mt and mp and strip_accents_lower(mt.group(1))[:5] != strip_accents_lower(mp.group(1))[:5]:
                    conflicts += 1
            if conflicts >= 3:
                for idx_m, rec in enumerate(run, start=1):
                    t_mvt = _extract_title_movement_text(rec["title"])
                    _, bare = _strip_leading_mvt_marker(t_mvt)
                    rec["part"] = f"{idx_m}. {bare}"
                    rec["mvt_num"] = str(idx_m)
                    rec["mvt_tot"] = str(len(run))
                    rec["repaired"] = True
                    rec["force_title_sync"] = True
                    rec["reasons"].append("repaired shifted Baroque movement PART from TITLE")

        # 2g. Fix Bach English Suite / Cello Suite combined-dance movement numbering gaps (1,2,3,4,6,7 -> 1..6) & Bourée typo
        for run in _build_runs(records):
            for rec in run:
                if rec["part"] and "Bourée" in rec["part"]:
                    rec["part"] = rec["part"].replace("Bourée", "Bourrée")
                    rec["repaired"] = True
                    rec["reasons"].append("fixed Bourrée spelling in PART")
            # Only renumber skipped movement gaps on Baroque suites/partitas that combine a dance pair (e.g. Menuet 1 & 2, Bourrée 1/2)
            has_combined_dance = any(
                rec["part"] and re.search(r"\b(?:Menuet|Minuet|Bourr[eé]e|Gavotte)\s+(?:1\s*[&/]\s*2|I\s*[&/-]\s*II)", rec["part"], re.I)
                for rec in run
            )
            if (
                has_combined_dance
                and re.search(r"\b(?:Suite|Partita)\b", run[0]["work"] or "", re.I)
                and len(run) >= 2
                and all(rec["part"] and re.match(r"^\d+\.\s+", rec["part"]) for rec in run)
            ):
                nums = [int(re.match(r"^(\d+)\.\s+", rec["part"]).group(1)) for rec in run]
                if nums[0] == 1 and nums != list(range(1, len(run) + 1)) and len(set(nums)) == len(run):
                    if max(nums) == len(run) + 1:
                        for idx_m, rec in enumerate(run, start=1):
                            bare = re.sub(r"^\d+\.\s+", "", rec["part"])
                            rec["part"] = f"{idx_m}. {bare}"
                            rec["mvt_num"] = str(idx_m)
                            rec["mvt_tot"] = str(len(run))
                            rec["repaired"] = True
                            rec["reasons"].append("fixed skipped movement numbering in contiguous suite")

        # 2g2. Number an isolated unnumbered interior movement (e.g. Marriner CD04 Shostakovich Op. 35 'Lento' -> '2. Lento')
        for run in _build_runs(records):
            if len(run) >= 3 and all(rec["part"] for rec in run):
                numbered_slots = [
                    int(m.group(1)) if (m := re.match(r"^(\d+)\.\s+", rec["part"])) else None
                    for rec in run
                ]
                if numbered_slots.count(None) == 1:
                    miss_i = numbered_slots.index(None)
                    expected_nums = list(range(1, len(run) + 1))
                    if all(
                        (idx_n == miss_i) or (numbered_slots[idx_n] == expected_nums[idx_n])
                        for idx_n in range(len(run))
                    ):
                        rec_m = run[miss_i]
                        rec_m["part"] = f"{miss_i + 1}. {rec_m['part']}"
                        rec_m["mvt_num"] = str(miss_i + 1)
                        rec_m["mvt_tot"] = str(len(run))
                        rec_m["repaired"] = True
                        rec_m["reasons"].append("added missing interior movement number in PART")

        # 2h. Propagate uniform exact per-disc recording date (YYYY-MM-DD) onto DISCSUBTITLE + RECORDINGDATE
        #     on multi-disc recitals (e.g. Horowitz on Television CD 1 Jan 2 / CD 2 Feb 1, 1968)
        exact_rec_dates = Counter(
            r["recorded_iso_date"]
            for r in records
            if r["recorded_iso_date"] and re.match(r"^\d{4}-\d{2}-\d{2}$", r["recorded_iso_date"])
        )
        if len(exact_rec_dates) == 1:
            iso_disc, cnt_iso = exact_rec_dates.most_common(1)[0]
            is_multi_disc_dir = bool(
                re.search(r"(?:^|/)(?:CD|Disc|Disk)\s*\d+$", dp, re.I)
                or any((r["disc_num"] or "").strip() not in ("", "1", "01") for r in records)
            )
            if cnt_iso >= 3 and is_multi_disc_dir:
                dsub = _format_recorded_disc_subtitle(iso_disc)
                has_applause_or_recital = any(
                    re.search(r"\b(?:applause|recital|television|live)\b", f"{r['album']} {r['orig_title'] or ''}", re.I)
                    for r in records
                )
                for r in records:
                    if dsub:
                        r["disc_subtitle"] = dsub
                    if not r["recorded_iso_date"]:
                        r["recorded_iso_date"] = iso_disc
                    if has_applause_or_recital:
                        r["is_live_flag"] = True

        # --- Pass 3: Lossless enrichment, work-consistent TITLE normalization & dual-schema tag sync ---
        for run in _build_runs(records):
            # Determine if ANY multi-part track in this work uses a Wave 1/2 defective TITLE separator
            has_sep_defect = False
            for rec in run:
                if not rec["part"]:
                    continue
                sep = _classify_polish_title_sep(
                    rec["title"], rec["work"], rec["part"], rec["section"], rec["composer"]
                )
                if sep in (
                    "hyphen_work_part",
                    "space_only_sep",
                    "tight_colon_no_space",
                    "duplicated_composer_prefix",
                    "composer_prefix_plus_hyphen",
                ):
                    has_sep_defect = True
                    break

            # Also activate runs that have a known missing Piano Sonata number (e.g. Pollini CD59),
            # known classical typo, or Debussy Book I No. 10 missing tempo 'Profondément calme'
            has_known_fix = any(
                (
                    rec["work"]
                    and rec["orig_title"]
                    and re.match(r"^Piano\s+Sonata\s+in\s+[A-G]", rec["work"], re.I)
                    and re.search(r"\bPiano\s+Sonata\s+no\.?\s*\d{1,2}\b", rec["orig_title"], re.I)
                )
                or (
                    rec["part"]
                    and rec["orig_title"]
                    and "cathedrale engloutie" in strip_accents_lower(rec["part"])
                    and "profondement calme" in strip_accents_lower(rec["orig_title"])
                    and "profondement calme" not in strip_accents_lower(rec["part"])
                )
                or any(
                    bad_s in (rec["work"] or "") or bad_s in (rec["part"] or "") or bad_s in (rec["orig_title"] or "")
                    for bad_s, _ in _POLISH_TYPO_FIXES
                )
                for rec in run
            )
            run_active = has_sep_defect or has_known_fix or any(x["repaired"] or x["force_title_sync"] for x in run)

            # 3a. Run-uniform lossless WORK enrichment from TITLE (missing catalog IDs / keys / instrumentation)
            if run_active and any(x["part"] and x["orig_title"] for x in run):
                base_w = run[0]["work"]
                enriched_w = base_w
                enriched_reasons: list[str] = []
                enriched_section: str | None = None
                for rec in run:
                    if not rec["orig_title"] or not rec["part"]:
                        continue
                    t_wp, _ = _extract_title_work_and_movement(rec["orig_title"], rec["composer"])
                    if t_wp:
                        ew, esec, ereasons = _enrich_work_from_title(
                            enriched_w, t_wp, has_subtitle=bool(rec["subtitle"])
                        )
                        if ew != enriched_w:
                            enriched_w = ew
                            enriched_reasons.extend(ereasons)
                        if esec and not enriched_section:
                            enriched_section = esec
                if enriched_w != base_w:
                    for rec in run:
                        rec["work"] = enriched_w
                        rec["repaired"] = True
                        rec["reasons"].extend(enriched_reasons)
                if enriched_section:
                    for rec in run:
                        if not rec["section"]:
                            rec["section"] = enriched_section
                            rec["repaired"] = True
                            rec["reasons"].append("preserved part/section from TITLE")

            for idx_m, rec in enumerate(run, start=1):
                w, s, p, ti = rec["work"], rec["section"], rec["part"], rec["title"]
                extra_title_subtitle: str | None = None

                # 3b. Lossless typo/diacritic repair + truncated-PART enrichment before syncing to TITLE
                if run_active and not rec["clear_mvt_tags"]:
                    # Fix known classical typos & restore diacritics from TITLE FIRST (so downstream checks see clean text)
                    fw, fp, fixed_typo = _fix_known_classical_typos(w, p, rec["orig_title"])
                    if fixed_typo:
                        if fw != w:
                            w = fw
                            rec["work"] = w
                        if fp != p:
                            p = fp
                            rec["part"] = p
                        rec["repaired"] = True
                        rec["reasons"].append("fixed classical spelling/diacritics in WORK/PART")
                    if p and rec["orig_title"]:
                        _, t_mvt = _extract_title_work_and_movement(rec["orig_title"], rec["composer"])
                        ep, sub_fr, p_reasons = _enrich_truncated_part_from_title(p, t_mvt, w, rec["orig_title"])
                        if ep != p:
                            p = ep
                            rec["part"] = p
                            rec["repaired"] = True
                            rec["reasons"].extend(p_reasons)
                        if sub_fr:
                            extra_title_subtitle = sub_fr
                    # Re-run diacritic/typo check if PART was enriched from TITLE
                    fw2, fp2, fixed_typo2 = _fix_known_classical_typos(w, p, rec["orig_title"])
                    if fixed_typo2:
                        if fw2 != w:
                            w = fw2
                            rec["work"] = w
                        if fp2 != p:
                            p = fp2
                            rec["part"] = p
                        rec["repaired"] = True
                        rec["reasons"].append("fixed classical spelling/diacritics in WORK/PART")
                    # Also repair explicit classical typos directly inside TITLE if TITLE isn't rebuilt below
                    if rec["title"]:
                        fixed_ti = rec["title"]
                        for bad_s, good_s in _POLISH_TYPO_FIXES:
                            if bad_s in fixed_ti:
                                fixed_ti = fixed_ti.replace(bad_s, good_s)
                        if fixed_ti != rec["title"]:
                            rec["title"] = fixed_ti
                            rec["repaired"] = True
                            rec["reasons"].append("fixed classical spelling/diacritics in TITLE")

                # 3c. Compute lossless target TITLE (preserving arrangements/editions/dedications/live markers)
                want_live_on_title = bool(
                    rec["live_tag"]
                    and (len(rec["live_tag"]) > 4 or not re.search(r"\blive\b", rec["album"], re.I))
                )
                if p:
                    title_has_noise = bool(
                        ti
                        and (
                            _POLISH_EDITION_NOISE_RE.search(ti)
                            or "  " in ti
                            or "\xa0" in ti
                            or "attaca" in ti.lower()
                        )
                    )
                    if has_sep_defect or rec["force_title_sync"] or (rec["repaired"] and title_has_noise):
                        work_quals, tail_quals = _extract_missing_qualifiers(rec["orig_title"], w, p, rec["composer"])
                        title_work = f"{w} {' '.join(work_quals)}" if work_quals else w
                        canonical_title = f"{title_work} — {s}: {p}" if s else f"{title_work}: {p}"
                        if extra_title_subtitle and strip_accents_lower(extra_title_subtitle) not in strip_accents_lower(canonical_title):
                            canonical_title = f"{canonical_title} {extra_title_subtitle}"
                        if tail_quals:
                            canonical_title = f"{canonical_title} {' '.join(tail_quals)}"
                        if want_live_on_title and f"({rec['live_tag']})" not in canonical_title:
                            canonical_title = f"{canonical_title} ({rec['live_tag']})"
                        rec["title"] = canonical_title
                else:
                    # Standalone track: clean edition noise/double spaces if WORK was cleaned, preserving live marker if needed
                    if rec["repaired"] and ti and (_POLISH_EDITION_NOISE_RE.search(ti) or "  " in ti or "\xa0" in ti):
                        clean_ti = _strip_edition_noise(ti) or ti
                        if want_live_on_title and f"({rec['live_tag']})" not in clean_ti:
                            clean_ti = f"{clean_ti} ({rec['live_tag']})"
                        rec["title"] = clean_ti

                # Sync GROUPING, SECTION, and Apple/Picard MOVEMENT* tags
                reason_str = "; ".join(dict.fromkeys(rec["reasons"])) or "Wave 2 classical WORK: PART title normalization"
                fm = rec["meta"]

                if rec["clear_mvt_tags"]:
                    for dk in ("PART", "MOVEMENTNAME", "MOVEMENTNUMBER", "MOVEMENTTOTAL"):
                        if _stage_polish_op(fm, aid, dk, None, reason_str, remove=True):
                            tags_staged += 1
                            files_touched.add(rec["fid"])
                            albums_touched.add(aid)
                if rec["clear_section"]:
                    if _stage_polish_op(fm, aid, "SECTION", None, reason_str, remove=True):
                        tags_staged += 1
                        files_touched.add(rec["fid"])
                        albums_touched.add(aid)
                elif s and s != rec["orig_section"]:
                    if _stage_polish_op(fm, aid, "SECTION", s, reason_str):
                        tags_staged += 1
                        files_touched.add(rec["fid"])
                        albums_touched.add(aid)
                if rec["clear_mvt_total"]:
                    if _stage_polish_op(fm, aid, "MOVEMENTTOTAL", None, reason_str, remove=True):
                        tags_staged += 1
                        files_touched.add(rec["fid"])
                        albums_touched.add(aid)

                if w != rec["orig_work"]:
                    if _stage_polish_op(fm, aid, "WORK", w, reason_str):
                        tags_staged += 1
                        files_touched.add(rec["fid"])
                        albums_touched.add(aid)

                new_grp = f"{w} — {s}" if (w and s) else w
                if new_grp and new_grp != rec["grouping"] and (rec["repaired"] or rec["clear_section"]):
                    if _stage_polish_op(fm, aid, "GROUPING", new_grp, reason_str):
                        tags_staged += 1
                        files_touched.add(rec["fid"])
                        albums_touched.add(aid)

                if not rec["clear_mvt_tags"] and p != rec["orig_part"]:
                    if _stage_polish_op(fm, aid, "PART", p, reason_str):
                        tags_staged += 1
                        files_touched.add(rec["fid"])
                        albums_touched.add(aid)
                    # Keep Apple/Picard MOVEMENTNAME aligned with updated PART
                    if p:
                        m_ar_p = re.match(r"^(\d+)\.\s+(.+)$", p)
                        new_mvt_name = m_ar_p.group(2).strip() if m_ar_p else p
                        if s and not new_mvt_name.lower().startswith(s.lower()):
                            new_mvt_name = f"{s}: {new_mvt_name}"
                        if _stage_polish_op(fm, aid, "MOVEMENTNAME", new_mvt_name, reason_str):
                            tags_staged += 1
                            files_touched.add(rec["fid"])
                            albums_touched.add(aid)

                if not rec["clear_mvt_tags"] and rec["repaired"]:
                    # Recompute movement number/total if this run was unified or renumbered
                    want_mn = rec["mvt_num"]
                    want_mt = rec["mvt_tot"]
                    if len(run) > 1 and all(x["part"] for x in run) and not rec["clear_mvt_total"]:
                        if want_mn is None:
                            m_ar_p = re.match(r"^(\d+)\.\s+", p or "")
                            want_mn = m_ar_p.group(1) if m_ar_p else str(idx_m)
                        if want_mt is None or int(_parse_leading_int(want_mt) or 0) < len(run):
                            want_mt = str(len(run))
                    if want_mn is not None:
                        if _stage_polish_op(fm, aid, "MOVEMENTNUMBER", str(want_mn), reason_str):
                            tags_staged += 1
                            files_touched.add(rec["fid"])
                            albums_touched.add(aid)
                    if want_mt is not None and not rec["clear_mvt_total"]:
                        if _stage_polish_op(fm, aid, "MOVEMENTTOTAL", str(want_mt), reason_str):
                            tags_staged += 1
                            files_touched.add(rec["fid"])
                            albums_touched.add(aid)

                if rec["title"] != rec["orig_title"]:
                    new_title = rec["title"]
                    if rec["has_short_title"] and w and p:
                        new_title = short_title(w, p, s, rec["composer"])
                    if _stage_polish_op(fm, aid, "TITLE", new_title, reason_str):
                        tags_staged += 1
                        files_touched.add(rec["fid"])
                        albums_touched.add(aid)

        # --- Pass 4: Stage album/disc/credit & Roon-native recording/live tags across ALL tracks on the disc ---
        new_album_for_summary: str | None = None
        for rec in records:
            fm = rec["meta"]
            r_reason = "; ".join(dict.fromkeys(rec["reasons"])) or "classical metadata polish"

            # Double-paren ALBUM cleanup ('((Remastered))' -> '(Remastered)')
            if rec["new_album_tag"]:
                if _stage_polish_op(fm, aid, "ALBUM", rec["new_album_tag"], "cleaned doubled parentheses in ALBUM"):
                    tags_staged += 1
                    files_touched.add(rec["fid"])
                    albums_touched.add(aid)
                    new_album_for_summary = rec["new_album_tag"]

            # Unsplit conductor-orchestra ARTIST fix
            if rec["new_artist"]:
                if _stage_polish_op(fm, aid, "ARTIST", rec["new_artist"], "split combined conductor-orchestra ARTIST"):
                    tags_staged += 1
                    files_touched.add(rec["fid"])
                    albums_touched.add(aid)

            # Fix mistagged / abbreviated / comma-joined COMPOSER
            if rec.get("new_composer"):
                comp_reason = r_reason if "COMPOSER" in r_reason else "normalized COMPOSER metadata"
                if _stage_polish_op(fm, aid, "COMPOSER", rec["new_composer"], comp_reason):
                    tags_staged += 1
                    files_touched.add(rec["fid"])
                    albums_touched.add(aid)

            # Populate structured ARRANGER credits (both relocated editor credits & explicit title arrangers)
            if rec["add_arrangers"]:
                existing_arr = list(orig_multival_by_fid.get(rec["fid"], {}).get("arranger", []))
                merged_arr = dedup_preserve(existing_arr + rec["add_arrangers"])
                arr_val = "; ".join(merged_arr)
                if arr_val != "; ".join(existing_arr):
                    if _stage_polish_op(fm, aid, "ARRANGER", arr_val, "populated structured ARRANGER credit"):
                        tags_staged += 1
                        files_touched.add(rec["fid"])
                        albums_touched.add(aid)

            # Preserve exact recording dates in BOTH ORIGINALDATE and Roon-native RECORDINGDATE
            if rec["recorded_iso_date"]:
                iso_d = rec["recorded_iso_date"]
                cur_od = (rec["orig_date"] or "").strip()
                if not cur_od or (len(iso_d) > len(cur_od) and iso_d.startswith(cur_od[:4])):
                    if _stage_polish_op(fm, aid, "ORIGINALDATE", iso_d, "preserved exact recording date in ORIGINALDATE"):
                        tags_staged += 1
                        files_touched.add(rec["fid"])
                        albums_touched.add(aid)
                cur_rd = (rec["orig_rec_date"] or "").strip()
                if not cur_rd or (len(iso_d) > len(cur_rd) and iso_d.startswith(cur_rd[:4])):
                    if _stage_polish_op(fm, aid, "RECORDINGDATE", iso_d, "preserved exact recording date in Roon RECORDINGDATE"):
                        tags_staged += 1
                        files_touched.add(rec["fid"])
                        albums_touched.add(aid)

            # Roon-native RECORDINGLOCATION (e.g. Frankfurt, Vienna)
            if rec["rec_location"] and not rec["orig_rec_loc"]:
                if _stage_polish_op(fm, aid, "RECORDINGLOCATION", rec["rec_location"], "preserved live venue in Roon RECORDINGLOCATION"):
                    tags_staged += 1
                    files_touched.add(rec["fid"])
                    albums_touched.add(aid)

            # Roon-native LIVE=1 flag
            if rec["is_live_flag"] and not rec["orig_live"]:
                if _stage_polish_op(fm, aid, "LIVE", "1", "preserved live performance indicator in Roon LIVE"):
                    tags_staged += 1
                    files_touched.add(rec["fid"])
                    albums_touched.add(aid)

            # Roon-native DISCSUBTITLE for multi-disc dated recitals (e.g. Horowitz TV CD 1 / CD 2)
            if rec["disc_subtitle"] and not rec["orig_discsub"]:
                if _stage_polish_op(fm, aid, "DISCSUBTITLE", rec["disc_subtitle"], "preserved per-disc recording date in DISCSUBTITLE"):
                    tags_staged += 1
                    files_touched.add(rec["fid"])
                    albums_touched.add(aid)

        if new_album_for_summary:
            prop_conn.execute(
                "UPDATE proposed_albums SET proposed_album = ? WHERE source_album_id = ?",
                (new_album_for_summary, aid),
            )

    for aid in albums_touched:
        cnt = prop_conn.execute(
            "SELECT COUNT(*) FROM proposed_file_tags WHERE source_album_id = ?",
            (aid,),
        ).fetchone()[0]
        prop_conn.execute(
            "UPDATE proposed_albums SET proposed_tag_change_count = ? WHERE source_album_id = ?",
            (cnt, aid),
        )
    return {
        "files_touched": len(files_touched),
        "tags_staged": tags_staged,
        "albums_touched": len(albums_touched),
    }


# ---------- Main Staging Builder ----------

def build_staging_database(
    orig_db_path: Path,
    cache_db_path: Path,
    out_db_path: Path,
    *,
    polish_classical_works: bool = False,
    short_titles: bool = False,
    preserve_nicknames: bool = True,
) -> None:
    t0 = time.monotonic()
    orig_db_path = orig_db_path.expanduser().resolve()
    out_db_path = out_db_path.expanduser().resolve()
    if orig_db_path == out_db_path:
        raise SystemExit("Error: output staging DB must be a separate file from music_catalog.db!")

    orig_sha = sha256_file(orig_db_path)
    mb_first_release_dates = load_cached_first_release_dates(cache_db_path)

    # Open original DB STRICTLY READ-ONLY
    src = sqlite3.connect(f"file:{orig_db_path}?mode=ro", uri=True, timeout=30)
    src.row_factory = sqlite3.Row

    tmp_out = out_db_path.with_name(out_db_path.name + ".tmp")
    for p in (tmp_out, Path(str(tmp_out) + "-wal"), Path(str(tmp_out) + "-shm")):
        if p.exists():
            p.unlink()

    dst = sqlite3.connect(str(tmp_out))
    dst.executescript(STAGING_SCHEMA_SQL)

    scan_run = src.execute("SELECT id, root_dir FROM scan_runs ORDER BY id DESC LIMIT 1").fetchone()
    policy_rules = {
        "read_only_music_folder": True,
        "human_review_required_before_write": True,
        "date_policy": "DATE holds release/reissue date of this edition (unified across sibling discs of multi-disc box sets — Item 3A); ORIGINALDATE holds original recording or first-release year (suppressing single-year inference on multi-year compilation ranges).",
        "artist_composer_policy": "Performers strictly in ARTIST / ALBUMARTIST (Option 1 orchestral standard: `Conductor / Orchestra` for symphonic works and `Soloist / Conductor / Orchestra` for concertos, with canonical orchestra & conductor names + dedicated per-track CONDUCTOR tag); non-performing composers strictly in COMPOSER.",
        "foreign_flac_policy": "Item 4B: Profile all foreign-only & hybrid FLACs; promote clean UTF-8 (NFC) native Vorbis comments from Unicode ID3 or CP950->UTF-8 decoded RIFF INFO (with NFKC/bracket cleanup) + promote all 377 hidden APIC covers to native FLAC Picture blocks; then strip 'riff'/'aiff' foreign APPLICATION blocks (preserving unrelated 'SMFM' blocks).",
        "classical_work_part_policy": "Dual-compatible Roon + Apple/Picard schema (preferring verified Roon WORK/MOVEMENT): WORK (shared), SECTION (Roon 3-level Act/Book/Part), PART (Roon numbered movement), MOVEMENTNAME (Apple/Picard unnumbered movement, section-prefixed on 3-level works), MOVEMENTNUMBER, MOVEMENTTOTAL, and GROUPING (legacy Work — Section).",
        "classical_title_policy": "2B-safe: keep normal classical TITLE tags untouched; stage targeted TITLE updates only for (1) minimal composer-prefix strip, (2) inverted-bracket unwrap, and (3) verified Roon-backed bare movement expansion (all requires_review=1).",
        "script_consistency_policy": "Favor native CJK/Japanese script for East Asian releases and clean Western titles/artists for Western releases; reject mixed-locale streaming anomalies, folder-year echoes, and bare composer titles.",
        "format_rollout_policy": "Item 5B: Phase 1 = native FLAC (Vorbis UTF-8); Phase 2a = bit-exact lossless ALAC->FLAC rewrap (2 albums / 26 files, PCM MD5 verified) -> Vorbis UTF-8; Phase 2b = native DSD DSF (30 albums / 358 files, audio untouched) standardized to ID3v2.4 UTF-8 with Vorbis-aligned TXXX:* + MVNM/MVIN/TDRC/TDOR; Phase 2c = lossy AAC M4A (2 albums / 5 files, audio untouched) via MP4 atoms + freeform iTunes atoms.",
    }
    dst.executemany(
        "INSERT INTO tag_format_mapping (canonical_key, vorbis_key, id3v24_utf8_frame, mp4_atom) VALUES (?, ?, ?, ?)",
        [(k, v[0], v[1], v[2]) for k, v in sorted(TAG_FORMAT_MAPPINGS.items())],
    )
    dst.execute(
        """
        INSERT INTO source_db_metadata
            (id, source_db_path, source_db_sha256, music_root_dir, source_scan_run_id, generated_at, policy_rules_json)
        VALUES (1, ?, ?, ?, ?, ?, ?)
        """,
        (
            str(orig_db_path),
            orig_sha,
            scan_run["root_dir"] if scan_run else "",
            scan_run["id"] if scan_run else None,
            dt.datetime.now(dt.timezone.utc).isoformat(),
            json.dumps(policy_rules, ensure_ascii=False),
        ),
    )

    # Preload albums + optional gemini adjudications + matches + track reconciliation + files + tags
    if not _has_table(src, "albums"):
        dst.close()
        src.close()
        raise SystemExit(
            f"Error: {orig_db_path} has no `albums` table. Run reconcile_catalogs.py "
            "(use `--sources none` for offline mode) before build_proposed_enrichment.py."
        )

    has_gemini_tbl = _has_table(src, "gemini_adjudications")
    has_matches_tbl = _has_table(src, "catalog_matches")
    has_track_recon_tbl = _has_table(src, "track_reconciliation")
    has_acoustid_tbl = _has_table(src, "acoustid_fingerprints")
    has_roon_tbl = _has_table(src, "roon_track_reconciliation")

    if has_gemini_tbl:
        albums = [
            dict(r)
            for r in src.execute("""
                SELECT a.*,
                       g.best_catalog_choice, g.best_catalog_confidence,
                       g.auto_enrich_safe_prob, g.primary_genre_category, g.classical_epoch,
                       g.is_compilation_prob, g.is_live_recording_prob,
                       g.swapped_composer_prob, g.tag_conflict_noise_prob,
                       g.canonical_date_source, g.local_tag_quality_score,
                       g.mb_same_release_prob, g.discogs_same_release_prob,
                       g.deezer_same_release_prob, g.itunes_same_release_prob,
                       g.acoustid_same_release_prob, g.roon_same_release_prob
                FROM albums a
                LEFT JOIN gemini_adjudications g ON g.album_id = a.id
                WHERE a.is_podcast = 0
                ORDER BY a.dir_path
            """)
        ]
    else:
        albums = []
        for r in src.execute("SELECT a.* FROM albums a WHERE a.is_podcast = 0 ORDER BY a.dir_path"):
            alb_d = dict(r)
            for col in _GEMINI_OPTIONAL_COLS:
                alb_d.setdefault(col, None)
            albums.append(alb_d)

    matches_by_album: dict[int, dict[str, dict[str, Any]]] = defaultdict(dict)
    if has_matches_tbl:
        for r in src.execute("SELECT * FROM catalog_matches"):
            matches_by_album[r["album_id"]][r["source"]] = dict(r)

    track_recon_by_file: dict[int, dict[str, Any]] = {}
    if has_track_recon_tbl:
        track_recon_by_file = {
            r["file_id"]: dict(r) for r in src.execute("SELECT * FROM track_reconciliation")
        }

    acoustid_by_file: dict[int, dict[str, Any]] = {}
    if has_acoustid_tbl:
        acoustid_by_file = {
            r["file_id"]: dict(r) for r in src.execute("SELECT * FROM acoustid_fingerprints")
        }

    roon_track_by_file: dict[int, dict[str, Any]] = {}
    if has_roon_tbl:
        roon_track_by_file = {
            r["file_id"]: dict(r) for r in src.execute("SELECT * FROM roon_track_reconciliation")
        }

    # Preload audio files by dir_path
    files_by_dir: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for r in src.execute("""
        SELECT f.*, s.title, s.artist, s.album, s.albumartist, s.composer, s.conductor,
               s.performer, s.date, s.originaldate, s.tracknumber, s.tracktotal,
               s.discnumber, s.disctotal, s.genre, s.label, s.catalognumber,
               s.isrc, s.barcode, s.media, s.musicbrainz_trackid, s.musicbrainz_albumid,
               s.discogs_release_id, s.comment
        FROM files f
        JOIN v_audio_summary s ON s.file_id = f.id
        WHERE f.is_audio = 1
        ORDER BY f.dir_path, f.filename
    """):
        files_by_dir[r["dir_path"]].append(dict(r))

    # Preload raw file_tags grouped by file_id
    tags_by_file: dict[int, list[dict[str, Any]]] = defaultdict(list)
    for r in src.execute("SELECT * FROM file_tags ORDER BY file_id, is_foreign, tag_order"):
        tags_by_file[r["file_id"]].append(dict(r))

    # Preload foreign embedded pictures grouped by file_id
    foreign_pics_by_file: dict[int, list[dict[str, Any]]] = defaultdict(list)
    for r in src.execute("SELECT * FROM embedded_pictures WHERE is_foreign = 1 ORDER BY file_id, pic_index"):
        foreign_pics_by_file[r["file_id"]].append(dict(r))

    # Preload strippable WAV/AIFF foreign APPLICATION blocks ('riff' / 'aiff' only; never touch 'SMFM')
    foreign_app_blocks_by_file: dict[int, list[dict[str, Any]]] = defaultdict(list)
    for r in src.execute(
        "SELECT file_id, app_id, byte_size FROM flac_application_blocks WHERE app_id IN ('riff', 'aiff') ORDER BY file_id, block_index"
    ):
        foreign_app_blocks_by_file[r["file_id"]].append(dict(r))

    staged_tags_by_file: dict[int, dict[str, str]] = defaultdict(dict)
    staged_actions_by_file: dict[int, dict[str, tuple[str, str | None]]] = defaultdict(dict)

    def stage_tag(
        f: dict[str, Any],
        album_id: int,
        tag_key: str,
        action: str,
        curr: str | None,
        prop: str | None,
        reason: str,
        provenance: str,
        confidence: float | None,
        requires_review: int = 1,
    ) -> None:
        tk = tag_key.upper()
        if action in ("add", "update", "promote_from_foreign") and prop is not None:
            s_prop = str(prop)
            if tk in CORE_TEXT_FIELDS:
                s_prop = clean_unicode_text(s_prop)
            if tk in ("ALBUMARTIST", "ARTIST"):
                s_prop = _normalize_albumartist_value(s_prop) or ""
            elif tk in ("COMPOSER", "CONDUCTOR"):
                s_prop = _normalize_entity_field(s_prop) or ""
            elif tk == "LABEL":
                s_prop = canonicalize_label_name(s_prop)
            elif tk == "CATALOGNUMBER":
                s_prop = sanitize_catalognumber(s_prop) or ""
            elif tk == "BARCODE":
                s_prop = sanitize_barcode(s_prop) or ""
            elif tk in ("DATE", "ORIGINALDATE"):
                s_prop = sanitize_date(s_prop) or ""
            elif tk == "GENRE":
                s_prop = normalize_genre(s_prop) or ""
            prop = s_prop

        if action in ("add", "update", "promote_from_foreign") and (prop is None or str(prop).strip() == ""):
            return
        if action == "update" and (curr or "") == (prop or ""):
            return
        r_phase, t_cont = classify_file_rollout(f.get("audio_format"), f.get("codec"))
        t_field = resolve_target_field(tk, t_cont)
        dst.execute(
            """
            INSERT OR REPLACE INTO proposed_file_tags (
                source_file_id, source_album_id, rel_path, abs_path, file_size, mtime_ns,
                audio_format, rollout_phase, target_container, target_field,
                tag_key, action, current_value, proposed_value, change_reason,
                source_provenance, confidence, requires_review, review_decision
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'pending')
            """,
            (
                f["id"], album_id, f["rel_path"], f["abs_path"], f["file_size"], f["mtime_ns"],
                f.get("audio_format") or "", r_phase, t_cont, t_field,
                tk, action, curr, prop, reason, provenance, confidence, requires_review,
            ),
        )
        staged_actions_by_file[f["id"]][tk] = (action, prop)
        if action == "remove_noise":
            staged_tags_by_file[f["id"]].pop(tk, None)
        elif prop is not None:
            staged_tags_by_file[f["id"]][tk] = prop

    def stage_production_credits(
        f: dict[str, Any],
        album_id: int,
        ftags: list[dict[str, Any]],
        credits_by_role: dict[str, list[str]],
        *,
        default_action: str,
        reason_template: str,
        provenance: str,
        confidence: float,
        requires_review: int = 1,
    ) -> None:
        if not credits_by_role:
            return
        _, f_cont = classify_file_rollout(f.get("audio_format"), f.get("codec"))
        if f_cont not in _SUPPORTED_PROD_CONTAINERS:
            return
        fid_local = f["id"]
        staged_f = staged_actions_by_file.get(fid_local, {})
        for role_k, role_names in credits_by_role.items():
            ex_role_vals = [
                t["value_text"]
                for t in ftags
                if t["is_foreign"] == 0 and t["normalized_key"] == role_k.lower() and t["value_text"]
            ]
            ex_role_raw = "; ".join(ex_role_vals) if ex_role_vals else None
            existing_tokens = [p for v in ex_role_vals for p in str(v).split(";")]
            already_staged = staged_f.get(role_k)
            if already_staged and already_staged[0] != "remove_noise" and already_staged[1]:
                existing_tokens.extend(str(already_staged[1]).split(";"))
            merged_roles = dedup_preserve(existing_tokens + role_names)
            new_role_val = "; ".join(merged_roles)
            if not new_role_val or new_role_val == (ex_role_raw or ""):
                continue
            if already_staged and new_role_val == (already_staged[1] or ""):
                continue
            action = "update" if ex_role_raw else (already_staged[0] if already_staged and already_staged[0] != "remove_noise" else default_action)
            stage_tag(
                f, album_id, role_k, action,
                ex_role_raw, new_role_val,
                reason_template.format(role=role_k.lower()),
                provenance, confidence, requires_review=requires_review,
            )

    # ---------- PART 1: Build Foreign-Only & Hybrid FLAC Profile ----------
    foreign_dir_profiles: dict[int, dict[str, Any]] = {}
    for alb in albums:
        aid = alb["id"]
        flist = files_by_dir.get(alb["dir_path"], [])
        flacs_with_foreign = [f for f in flist if f["audio_format"] == "FLAC" and f["foreign_tag_count"] > 0]
        if not flacs_with_foreign:
            continue

        is_fonly = all(f["native_tag_count"] == 0 for f in flacs_with_foreign)
        mode = "foreign_only" if is_fonly else "native+foreign"
        containers_set: set[str] = set()
        for f in flacs_with_foreign:
            for c_name in json.loads(f["tag_containers"] or "[]"):
                containers_set.add(c_name)

        has_aiff_id3 = any("aiff_id3" in c for c in containers_set)
        has_riff_id3 = any("riff_id3" in c for c in containers_set)
        has_riff_info = any("riff_info" in c for c in containers_set)
        has_bext = any("bext" in c for c in containers_set)

        if not is_fonly:
            bucket = "hybrid_vorbis_plus_foreign"
        elif has_aiff_id3:
            bucket = "aiff_id3_only"
        elif has_riff_id3:
            bucket = "riff_id3_plus_info" if has_riff_info else "riff_id3_only"
        else:
            bucket = "riff_info_only_cp950"

        nat_keys: set[str] = set()
        fgn_keys: set[str] = set()
        cp950_cnt = 0
        cp1252_cnt = 0
        riff_mojibake = 0
        wxxx_qmark = 0
        sample_issues: list[str] = []

        for f in flacs_with_foreign:
            for t in tags_by_file.get(f["id"], []):
                if t["is_foreign"] == 0:
                    nat_keys.add(t["normalized_key"])
                else:
                    fgn_keys.add(t["normalized_key"])
                    ex = t["extra_json"] or ""
                    if "cp950" in ex:
                        cp950_cnt += 1
                    if "cp1252" in ex:
                        cp1252_cnt += 1
                    val = t["value_text"] or ""
                    if "???" in val:
                        if t["tag_source"] == "flac_foreign_riff_info":
                            riff_mojibake += 1
                        elif t["frame_id"] == "WXXX":
                            wxxx_qmark += 1

        if riff_mojibake:
            sample_issues.append(f"{riff_mojibake} lossy '???' RIFF INFO tags (clean Unicode available in companion RIFF ID3)")
        if wxxx_qmark:
            sample_issues.append(f"{wxxx_qmark} Latin-1 '?' Discogs WXXX URL slugs (release ID intact, cleanable)")
        if cp950_cnt:
            sample_issues.append(f"{cp950_cnt} CP950/Big5 encoded RIFF INFO values (incl. fullwidth Latin sort tags)")
        if cp1252_cnt:
            sample_issues.append(f"{cp1252_cnt} Windows-1252 encoded RIFF INFO values")

        if bucket == "aiff_id3_only":
            strat = "4B: Promote clean UTF-8 AIFF ID3v2 tags -> native FLAC Vorbis comments + promote embedded APIC -> FLAC Picture blocks + sanitize Discogs WXXX URLs; then strip 'aiff' foreign APPLICATION blocks."
        elif bucket == "riff_id3_plus_info":
            strat = "4B: Promote strictly from companion Unicode RIFF ID3v2 (ignore lossy RIFF INFO!) -> native UTF-8 Vorbis comments + promote embedded APIC -> FLAC Picture blocks; then strip 'riff' foreign APPLICATION blocks."
        elif bucket == "riff_info_only_cp950":
            strat = "4B: Convert CP950/Big5 RIFF INFO -> canonical UTF-8 (NFC) native Vorbis comments (NFKC + bracket cleanup on Latin sort tags); enrich missing fields from catalog; then strip 'riff' foreign APPLICATION blocks."
        else:
            missing_useful = sorted((fgn_keys - nat_keys) - {"bext_coding_history", "bext_origination_date", "bext_origination_time", "itunnorm", "itunpgap", "itunes_cddb_ids"})
            strat = (
                f"4B: Preserve native Vorbis comments; selectively backfill missing clean UTF-8 foreign fields ({', '.join(missing_useful) or 'none'}) skipping 'Unknown' noise; then strip redundant 'riff'/'aiff' foreign APPLICATION blocks."
            )

        strip_blk_cnt = sum(len(foreign_app_blocks_by_file.get(f["id"], [])) for f in flacs_with_foreign)
        reclaim_bytes = sum(b["byte_size"] for f in flacs_with_foreign for b in foreign_app_blocks_by_file.get(f["id"], []))

        prof = {
            "source_album_id": aid,
            "dir_path": alb["dir_path"],
            "mode": mode,
            "bucket": bucket,
            "flac_file_count": len(flacs_with_foreign),
            "containers_json": json.dumps(sorted(containers_set)),
            "native_tag_rows": sum(f["native_tag_count"] for f in flacs_with_foreign),
            "foreign_tag_rows": sum(f["foreign_tag_count"] for f in flacs_with_foreign),
            "foreign_picture_count": sum(len(foreign_pics_by_file.get(f["id"], [])) for f in flacs_with_foreign),
            "cp950_tag_rows": cp950_cnt,
            "cp1252_tag_rows": cp1252_cnt,
            "riff_info_mojibake_rows": riff_mojibake,
            "wxxx_qmark_url_rows": wxxx_qmark,
            "strip_block_count": strip_blk_cnt,
            "reclaimable_bytes": reclaim_bytes,
            "foreign_keys_json": json.dumps(sorted(fgn_keys)),
            "native_only_keys_json": json.dumps(sorted(nat_keys - fgn_keys)),
            "foreign_only_keys_json": json.dumps(sorted(fgn_keys - nat_keys)),
            "promotion_strategy": strat,
            "sample_issues": "; ".join(sample_issues) if sample_issues else None,
        }
        foreign_dir_profiles[aid] = prof
        dst.execute(
            """
            INSERT INTO foreign_flac_profile (
                source_album_id, dir_path, mode, bucket, flac_file_count, containers_json,
                native_tag_rows, foreign_tag_rows, foreign_picture_count,
                cp950_tag_rows, cp1252_tag_rows, riff_info_mojibake_rows, wxxx_qmark_url_rows,
                strip_block_count, reclaimable_bytes,
                foreign_keys_json, native_only_keys_json, foreign_only_keys_json,
                promotion_strategy, sample_issues
            ) VALUES (
                :source_album_id, :dir_path, :mode, :bucket, :flac_file_count, :containers_json,
                :native_tag_rows, :foreign_tag_rows, :foreign_picture_count,
                :cp950_tag_rows, :cp1252_tag_rows, :riff_info_mojibake_rows, :wxxx_qmark_url_rows,
                :strip_block_count, :reclaimable_bytes,
                :foreign_keys_json, :native_only_keys_json, :foreign_only_keys_json,
                :promotion_strategy, :sample_issues
            )
            """,
            prof,
        )

    # ---------- PART 1.5 (Item 3A): Precompute DATE / ORIGINALDATE & Unify Multi-Disc Box-Set DATE ----------
    date_plans: dict[int, dict[str, Any]] = {}
    rg_members: dict[str, list[int]] = defaultdict(list)

    for alb in albums:
        aid = alb["id"]
        dp = alb["dir_path"]
        flist = files_by_dir.get(dp, [])
        matches = matches_by_album.get(aid, {})
        ctx = _resolve_album_match_context(alb, matches, has_gemini_tbl)
        adj_src = ctx["adj_src"]
        safe_p = ctx["safe_p"]
        gate = ctx["gate"]
        trusted_m = ctx["trusted_m"]
        mb_m = ctx["mb_m"]
        dc_m = ctx["dc_m"]
        ac_m = ctx["ac_m"]

        curr_date_raw = alb["local_date"]
        curr_date = sanitize_date(curr_date_raw)
        curr_orig_raw = next((f["originaldate"] for f in flist if f["originaldate"]), None)
        curr_orig_date = sanitize_date(curr_orig_raw)
        edition_src_m = (
            mb_m if (mb_m and mb_m.get("remote_date"))
            else (dc_m if (dc_m and dc_m.get("remote_date"))
                  else (trusted_m if (trusted_m and trusted_m.get("remote_date")) else None))
        )
        edition_date = sanitize_date(edition_src_m["remote_date"]) if edition_src_m else None
        mb_frd = sanitize_date(mb_first_release_dates.get(mb_m["remote_id"])) if mb_m and mb_m.get("remote_id") else None

        # Item 3A: Suppress single-year ORIGINALDATE inference on multi-year career compilation ranges (e.g., 1956-1980)
        title_plus_path = f"{alb['local_album'] or ''} {dp}"
        is_year_range_comp = bool(YEAR_RANGE_RE.search(title_plus_path))
        title_years = [] if is_year_range_comp else [int(y) for y in YEAR_IN_TITLE_RE.findall(title_plus_path)]
        earliest_title_year = min(title_years) if title_years else None

        ly = parse_year(curr_date)
        ey = parse_year(edition_date)
        oy = parse_year(curr_orig_date)
        fy = parse_year(mb_frd)

        prop_date = curr_date
        date_note = "kept_local_date"
        prop_orig_date = curr_orig_date
        orig_note = "kept_local_originaldate" if curr_orig_date else None
        date_issues: list[str] = []

        if edition_date:
            if not curr_date:
                prop_date = edition_date
                date_note = f"filled_release_date_from_{trusted_m['source'] if trusted_m else 'catalog'}"
            elif ly and ey and ey > ly:
                prop_date = edition_date
                date_note = f"updated_to_reissue_year({ey}); moved_earlier_local_year({ly})_to_ORIGINALDATE"
                if not oy or ly < oy:
                    prop_orig_date = curr_date
                    orig_note = f"preserved_earlier_local_date({curr_date})_as_original_year"
                date_issues.append("date_split_reissue_vs_original")
            elif ly and ey and ey == ly:
                if len(edition_date) > len(curr_date or ""):
                    prop_date = edition_date
                    date_note = "refined_date_precision_same_year"
            elif ly and ey and ly > ey:
                prop_date = curr_date
                date_note = f"kept_later_local_reissue_year({ly}); catalog_year({ey})_used_for_ORIGINALDATE"
                if not oy or ey < oy:
                    prop_orig_date = edition_date
                    orig_note = f"earlier_catalog_year({edition_date})_as_ORIGINALDATE"
                date_issues.append("date_reissue_later_than_catalog")

        prop_dy = parse_year(prop_date)
        prop_oy = parse_year(prop_orig_date)
        if mb_frd and fy:
            if not prop_oy or fy < prop_oy:
                if not prop_dy or fy < prop_dy:
                    prop_orig_date = mb_frd
                    orig_note = f"mb_release_group_first_release_date({mb_frd})"
        if earliest_title_year and (not prop_oy or earliest_title_year < prop_oy) and (not prop_dy or earliest_title_year < prop_dy):
            if earliest_title_year <= 2015:
                prop_orig_date = str(earliest_title_year)
                orig_note = f"inferred_recording_year_from_title_or_folder({earliest_title_year})_verify"

        # Metadata for box-set majority/edition unification tie-breaking
        ed_fmt = (edition_src_m.get("remote_format") or "") if edition_src_m else ""
        ed_catno = (edition_src_m.get("remote_catno") or "") if edition_src_m else ""
        is_vinyl = ("vinyl" in ed_fmt.lower()) or ed_catno.upper().startswith("HLP-")

        date_plans[aid] = {
            "curr_date": curr_date_raw,
            "curr_orig_date": curr_orig_raw,
            "prop_date": sanitize_date(prop_date),
            "date_note": date_note,
            "prop_orig_date": sanitize_date(prop_orig_date),
            "orig_note": orig_note,
            "date_issues": date_issues,
            "is_confirmed": 1 if gate in ("auto_enrich_ready", "needs_review") else 0,
            "is_catalog_backed": 1 if (edition_date is not None and adj_src != "other") else 0,
            "has_catno": 1 if bool(ed_catno.strip()) else 0,
            "is_cd_or_digital": 0 if is_vinyl else 1,
        }
        rgk = alb.get("release_group_key")
        if rgk:
            rg_members[rgk].append(aid)

    # Unify DATE across sibling discs of multi-disc box sets while preserving valid per-disc ORIGINALDATE
    for rgk, member_ids in rg_members.items():
        if len(member_ids) < 2:
            continue
        distinct_dates = {date_plans[m]["prop_date"] for m in member_ids if date_plans[m]["prop_date"]}
        if len(distinct_dates) <= 1:
            continue

        def _date_score(d: str) -> tuple[int, int, int, int, int, int]:
            sup = [date_plans[m] for m in member_ids if date_plans[m]["prop_date"] == d]
            return (
                sum(x["is_confirmed"] for x in sup),
                sum(x["is_catalog_backed"] for x in sup),
                len(sup),
                sum(x["has_catno"] for x in sup),
                sum(x["is_cd_or_digital"] for x in sup),
                len(d),
            )

        unified_date = max(distinct_dates, key=_date_score)
        uy = parse_year(unified_date)

        for mid in member_ids:
            pl = date_plans[mid]
            if pl["prop_date"] == unified_date:
                continue
            ly = parse_year(pl["curr_date"])
            oy = parse_year(pl["curr_orig_date"])
            pl["prop_date"] = unified_date
            pl["date_note"] = f"boxset_unified_date({unified_date})"
            if ly and uy and uy > ly:
                if not oy or ly < oy:
                    pl["prop_orig_date"] = sanitize_date(pl["curr_date"])
                    pl["orig_note"] = f"preserved_earlier_local_date({pl['curr_date']})_under_boxset_date({unified_date})"
                if "date_split_reissue_vs_original" not in pl["date_issues"]:
                    pl["date_issues"].append("date_split_reissue_vs_original")
            else:
                # Clear redundant ORIGINALDATE if it now equals the unified DATE and wasn't natively on disk
                if pl["curr_orig_date"] is None and parse_year(pl["prop_orig_date"]) == uy:
                    pl["prop_orig_date"] = None
                    pl["orig_note"] = None
                pl["date_issues"] = [i for i in pl["date_issues"] if i != "date_split_reissue_vs_original"]

    # ---------- PART 2: Per-Album & Per-Track Proposed Enrichments + Classical WORK/PART Audit ----------
    for alb in albums:
        aid = alb["id"]
        dp = alb["dir_path"]
        flist = files_by_dir.get(dp, [])
        matches = matches_by_album.get(aid, {})
        ctx = _resolve_album_match_context(alb, matches, has_gemini_tbl)
        adj_src = ctx["adj_src"]
        safe_p = ctx["safe_p"]
        is_classical = ctx["is_classical"]
        gate = ctx["gate"]
        trusted_m = ctx["trusted_m"]
        mb_m = ctx["mb_m"]
        dc_m = ctx["dc_m"]
        ac_m = ctx["ac_m"]
        it_m = ctx["it_m"]
        dz_m = ctx["dz_m"]
        roon_m = ctx["roon_m"]
        roon_confirmed = ctx["roon_confirmed"]
        is_asian = is_asian_release(alb)

        album_issues: list[str] = []
        if not has_gemini_tbl:
            album_issues.append("unadjudicated_heuristic_mode")
        if alb["tag_origin"] == "untagged":
            album_issues.append("untagged_audio")
        elif alb["tag_origin"] == "foreign_only":
            album_issues.append("foreign_only_flac")
        if (alb["swapped_composer_prob"] or 0) >= 0.70:
            album_issues.append("swapped_composer_artist")
        if (alb["tag_conflict_noise_prob"] or 0) >= 0.70:
            album_issues.append("tag_conflict_or_noise")
        if adj_src == "other":
            album_issues.append("heuristic_matches_rejected_by_gemini")

        # --- Policy #2 + Item 3A: DATE (release/reissue, box-set unified) vs ORIGINALDATE (original recording/first release) ---
        dplan = date_plans[aid]
        curr_date = dplan["curr_date"]
        curr_orig_date = dplan["curr_orig_date"]
        prop_date = dplan["prop_date"]
        date_note = dplan["date_note"]
        prop_orig_date = dplan["prop_orig_date"]
        orig_note = dplan["orig_note"]
        album_issues.extend(dplan["date_issues"])

        # --- Policy #3 + User Decision #2: Prefer Roon performer-first ALBUMARTIST (strictly performers in ARTIST/ALBUMARTIST, composer in COMPOSER) ---
        # Fallback remote artist order: verified Roon -> verified iTunes (performer-first) -> trusted_m
        roon_clean_aa = (
            clean_roon_artist_for_albumartist(
                roon_m["remote_artist"] if roon_m else None,
                is_classical,
                is_asian,
                alb.get("is_compilation_prob"),
            )
            if roon_confirmed
            else None
        )
        fallback_remote_artist = (
            roon_clean_aa
            or (it_m["remote_artist"] if it_m and passes_script_guard(it_m.get("remote_artist"), is_asian) else None)
            or (trusted_m["remote_artist"] if trusted_m and passes_script_guard(trusted_m.get("remote_artist"), is_asian) else None)
        )
        role_res = separate_performers_and_composers(
            alb["local_artist"],
            alb["local_albumartist"],
            alb["local_composer"],
            alb["local_album"],
            dp,
            fallback_remote_artist,
            is_classical,
        )
        # Prefer Roon performer-first ALBUMARTIST on classical albums (and whenever local is missing/dirty),
        # but never downgrade a clean multi-word local performer name to a truncated single-word stage name (e.g. 'Yundi Li' -> 'Yundi').
        loc_clean_aa = (role_res["proposed_albumartist"] or alb["local_albumartist"] or "").strip()
        roon_is_truncated_subset = bool(
            roon_clean_aa
            and loc_clean_aa
            and len(roon_clean_aa.split()) == 1
            and len(loc_clean_aa.split()) >= 2
            and strip_accents_lower(roon_clean_aa) in strip_accents_lower(loc_clean_aa).split()
        )
        albumartist_provenance = "artist_composer_policy"
        if is_classical and roon_clean_aa and not roon_is_truncated_subset:
            prop_albumartist = roon_clean_aa
            albumartist_provenance = "roon_preferred_albumartist"
        elif (not role_res["proposed_albumartist"]) and roon_clean_aa:
            prop_albumartist = roon_clean_aa
            albumartist_provenance = "roon_preferred_albumartist"
        else:
            prop_albumartist = role_res["proposed_albumartist"] or alb["local_albumartist"]

        # Option 1: Normalize orchestral & concerto classical ALBUMARTIST (`Conductor / Orchestra` | `Soloist / Conductor / Orchestra`)
        orch_plan = normalize_orchestral_albumartist(
            alb, flist, roon_m, roon_confirmed, mb_m, dc_m, it_m, matches,
            roon_track_by_file, roon_clean_aa, is_classical, is_asian,
        )
        if orch_plan["albumartist"]:
            prop_albumartist = orch_plan["albumartist"]
            albumartist_provenance = "orchestral_policy_option1"
        elif (
            is_classical
            and albumartist_provenance == "roon_preferred_albumartist"
            and alb.get("local_albumartist")
            and not any(sep in (prop_albumartist or "") for sep in ("/", ",", "&", ";"))
        ):
            # Preserve genuine chamber/duo co-performers & ensembles from clean local_albumartist
            # when Roon collapsed ALBUMARTIST to a single soloist (e.g., [364] Siggi String Quartet,
            # [10] Gerald Moore, [148] Charles Reiner, [340] Borodin Quartet & Georg Hortnagel).
            raw_loc_aa = alb["local_albumartist"].strip()
            raw_loc_parts = [p.strip() for p in re.split(r"[\r\n;,]+", raw_loc_aa) if p.strip()]
            has_composer_or_orch = any(
                is_dead_composer(re.sub(r"\s*\([^)]*\)\s*", " ", p).strip())
                or scan_canonical_entities(p, CANONICAL_ORCHESTRAS)
                or scan_canonical_entities(p, CANONICAL_CONDUCTORS)
                for p in raw_loc_parts
            )
            if not has_composer_or_orch and not ("/" in raw_loc_aa and any(is_dead_composer(x.strip()) for x in raw_loc_aa.split("/"))):
                clean_co_perfs: list[str] = []
                for p in raw_loc_parts:
                    cp = re.sub(r"\s*\([^)]*\)\s*", " ", p).strip()
                    cp = " ".join(cp.replace("\xa0", " ").split())
                    if cp and cp.lower() not in GARBAGE_VALUES and cp not in clean_co_perfs:
                        clean_co_perfs.append(cp)
                roon_k = strip_accents_lower(prop_albumartist)
                if 2 <= len(clean_co_perfs) <= 4 and any(strip_accents_lower(cp) == roon_k for cp in clean_co_perfs):
                    prop_albumartist = " / ".join(clean_co_perfs)
                    albumartist_provenance = "chamber_coperformer_preserved"

        prop_albumartist = _normalize_albumartist_value(prop_albumartist)
        prop_composer = _normalize_entity_field(role_res["proposed_composer"])
        if role_res["notes"]:
            album_issues.extend(role_res["notes"][:4])

        # --- Release-level metadata proposals + User Decision #4 (Script-Consistency Guard on ALBUM) ---
        roon_title_ok = (
            roon_confirmed
            and is_clean_roon_album_title(roon_m["remote_title"] if roon_m else None, alb["local_album"], is_classical, is_asian)
        )
        loc_alb = (alb["local_album"] or "").strip() or None
        prop_album = loc_alb
        album_title_prov = "local_kept"
        album_title_reason = "Fill missing ALBUM from reconciled catalog"

        if not loc_alb:
            # Untagged album: prefer clean script-consistent Roon title, then MB, Discogs, trusted_m
            if roon_title_ok:
                prop_album = roon_m["remote_title"].strip()
                album_title_prov = "roon_verified"
                album_title_reason = "Fill missing ALBUM from verified Roon Core (script-consistent)"
            else:
                for cand_m in (mb_m, dc_m, it_m, trusted_m):
                    if cand_m and passes_script_guard(cand_m.get("remote_title"), is_asian):
                        prop_album = cand_m["remote_title"].strip()
                        album_title_prov = f"{cand_m['source']}_verified"
                        break
            # Fallback for untagged Western albums whose confirmed catalog entry is bilingual (e.g., JP + English)
            if not prop_album and not is_asian:
                for cand_t in (
                    roon_m.get("remote_title") if (roon_confirmed and roon_m) else None,
                    mb_m.get("remote_title") if mb_m else None,
                    trusted_m.get("remote_title") if trusted_m else None,
                ):
                    if cand_t and NON_WESTERN_SCRIPT_RE.search(cand_t):
                        m_en = re.search(r"([A-Z][A-Za-zÀ-ÖØ-öø-ÿ0-9\s:&,'\"()\.\-]{12,})$", cand_t.strip())
                        if m_en and passes_script_guard(m_en.group(1), False):
                            prop_album = m_en.group(1).strip()
                            album_title_prov = "bilingual_script_guard"
                            album_title_reason = "Rule 4 (script consistency): extracted clean Western half of bilingual title"
                            break
                if not prop_album:
                    leaf = dp.split("/")[-1].strip()
                    if passes_script_guard(leaf, False):
                        prop_album = leaf
                        album_title_prov = "folder_script_guard"
        elif is_asian:
            # East Asian release: strip Discogs bilingual ' = English' suffix (keep Chinese-only title)
            if " = " in loc_alb:
                eq_parts = [p.strip() for p in loc_alb.split(" = ") if p.strip()]
                if len(eq_parts) >= 2 and CJK_KANA_RE.search(eq_parts[0]) and not CJK_KANA_RE.search(" ".join(eq_parts[1:])):
                    prop_album = eq_parts[0]
                    album_title_prov = "discogs_bilingual_cjk_clean"
                    album_title_reason = "Rule 4: keep Chinese-only title (strip Discogs '= English' suffix)"
            # Favor native CJK/Japanese script if local is romanized/English
            elif not CJK_KANA_RE.search(loc_alb):
                if roon_title_ok and CJK_KANA_RE.search(roon_m["remote_title"] or ""):
                    prop_album = roon_m["remote_title"].strip()
                    album_title_prov = "roon_script_guard"
                    album_title_reason = "Rule 4 (script consistency): promote native CJK/JP album title from Roon"
                else:
                    for cand_m in (mb_m, dc_m, it_m):
                        if cand_m and CJK_KANA_RE.search(cand_m.get("remote_title") or "") and passes_script_guard(cand_m.get("remote_title"), True):
                            prop_album = cand_m["remote_title"].strip()
                            album_title_prov = f"{cand_m['source']}_script_guard"
                            album_title_reason = f"Rule 4 (script consistency): promote native CJK/JP album title from {cand_m['source']}"
                            break
        else:
            # Western release: upgrade dirty folder/box-set local ALBUM titles using clean Roon (or MB) Western title
            if DIRTY_LOCAL_ALBUM_RE.search(loc_alb) or NON_WESTERN_SCRIPT_RE.search(loc_alb):
                if roon_title_ok:
                    prop_album = roon_m["remote_title"].strip()
                    album_title_prov = "roon_script_guard"
                    album_title_reason = "Rule 4 (script/clean title): replace dirty local ALBUM with clean Roon title"
                elif mb_m and passes_script_guard(mb_m.get("remote_title"), False) and not (is_classical and is_dead_composer(mb_m.get("remote_title") or "")):
                    prop_album = mb_m["remote_title"].strip()
                    album_title_prov = "musicbrainz_script_guard"
                    album_title_reason = "Rule 4 (script/clean title): replace dirty local ALBUM with clean MusicBrainz title"
        prop_album = clean_unicode_text(prop_album) if prop_album else None
        raw_prop_label = alb["local_label"] or role_res["extracted_label"] or (
            (mb_m["remote_label"] if mb_m and mb_m.get("remote_label") else None)
            or (dc_m["remote_label"] if dc_m and dc_m.get("remote_label") else None)
            or (trusted_m["remote_label"] if trusted_m and trusted_m.get("remote_label") else None)
        )
        prop_label = canonicalize_label_name(raw_prop_label) if raw_prop_label else None
        prop_catno = (
            sanitize_catalognumber(alb["local_catno"])
            or (sanitize_catalognumber(mb_m.get("remote_catno")) if mb_m else None)
            or (sanitize_catalognumber(dc_m.get("remote_catno")) if dc_m else None)
        )
        prop_barcode = (
            sanitize_barcode(alb["local_barcode"])
            or (sanitize_barcode(mb_m.get("remote_barcode")) if mb_m else None)
            or (sanitize_barcode(dc_m.get("remote_barcode")) if dc_m else None)
            or (sanitize_barcode(dz_m.get("remote_barcode")) if dz_m else None)
        )
        raw_loc_genre = (alb["local_genre"] or "").strip() or None
        norm_loc_genre = normalize_genre(raw_loc_genre)
        prop_genre = norm_loc_genre
        genre_norm_reason: str | None = None
        if raw_loc_genre and raw_loc_genre.lower() in GENRE_NORMALIZATION_MAP:
            prop_genre, genre_norm_reason = GENRE_NORMALIZATION_MAP[raw_loc_genre.lower()]
        elif norm_loc_genre and raw_loc_genre and norm_loc_genre != raw_loc_genre:
            prop_genre = norm_loc_genre
            genre_norm_reason = f"Normalize GENRE '{raw_loc_genre}' -> '{norm_loc_genre}'"
        elif not norm_loc_genre:
            it_genre = normalize_genre(it_m.get("remote_genre")) if it_m else None
            dc_genre = normalize_genre(dc_m.get("remote_genre")) if dc_m else None
            if alb["primary_genre_category"] == "jazz":
                # Align missing jazz genres to clean top-level 'Jazz' (library majority) rather than multi-style Discogs strings
                prop_genre = (
                    (it_genre if it_genre and it_genre.strip().lower() == "jazz" else None)
                    or "Jazz"
                )
            else:
                prop_genre = (
                    dc_genre
                    or it_genre
                    or (alb["primary_genre_category"].replace("_", " ").title() if alb["primary_genre_category"] else None)
                )
        prop_genre = normalize_genre(prop_genre)
        prop_mb_id = alb["embedded_mb_albumid"] or (mb_m["remote_id"] if mb_m else None)
        prop_dc_url = alb["embedded_discogs_url"] or (dc_m["remote_url"] if dc_m else alb["discogs_url"])
        if prop_dc_url and "???" in prop_dc_url:
            m_dc = DISCOGS_URL_ID_RE.search(prop_dc_url)
            if m_dc:
                prop_dc_url = f"https://www.discogs.com/{m_dc.group(1)}/{m_dc.group(2)}"

        # --- Stage Track-Level Proposals (`proposed_file_tags` & `proposed_artwork_promotions`) ---
        prov_label = f"{trusted_m['source']}_verified" if trusted_m else "local_policy_rule"
        conf_val = float(safe_p) if safe_p is not None else 0.50
        needs_rev_global = 0 if gate == "auto_enrich_ready" else 1
        artwork_staged_count = 0

        # Track-level Classical WORK / PART / MOVEMENT parsing & per-track composer aggregation
        classical_parsed_rows: list[tuple[dict[str, Any], dict[str, Any]]] = []
        album_track_composers: list[str] = []

        # Determine whether a single-composer album-level fallback is strictly safe (never smear mixed-composer albums!)
        distinct_embedded_composers = {
            c
            for f_chk in flist
            for part in re.split(r"[;\n]+", f_chk.get("composer") or "")
            for c in [canonicalize_composer_token(part)]
            if c
        }
        alb_text_lower = f"{alb.get('local_album') or ''} {dp}".lower()
        album_single_composer_safe: str | None = None
        if (
            is_classical
            and prop_composer
            and ";" not in prop_composer
            and len(distinct_embedded_composers) <= 1
            and (alb.get("is_compilation_prob") or 0) < 0.70
            and "various" not in (alb.get("local_albumartist") or "").lower()
            and "etc." not in alb_text_lower
            and "etc_" not in alb_text_lower
            and "best of" not in alb_text_lower
        ):
            # Also verify no second classical composer appears in album title/path
            alb_scanned = scan_composers_in_text(f"{alb.get('local_album') or ''} {dp}", ALL_CLASSICAL_COMPOSERS, min_key_len=5)
            if len(alb_scanned) <= 1:
                album_single_composer_safe = prop_composer

        # Detect whether this album belongs to a multi-disc release so untagged track recovery
        # never writes per-disc TRACKNUMBER without also staging DISCNUMBER (prevents interleaved discs).
        album_matches_dict = matches_by_album.get(aid, {})
        cand_disc_counts = [
            int(m["remote_disc_count"])
            for src_k, m in album_matches_dict.items()
            if src_k in ("musicbrainz", "roon", "acoustid", "discogs") and m.get("remote_disc_count")
        ]
        folder_cd_cnt_m = re.search(r"\b(\d+)\s*CDs?\b", os.path.basename(dp), re.I)
        if folder_cd_cnt_m and int(folder_cd_cnt_m.group(1)) > 1:
            cand_disc_counts.append(int(folder_cd_cnt_m.group(1)))
        cand_disc_nums = []
        for _f in flist:
            _tr = track_recon_by_file.get(_f["id"])
            if _tr and _tr.get("remote_disc"):
                cand_disc_nums.append(int(_tr["remote_disc"]))
            _rr = roon_track_by_file.get(_f["id"])
            if roon_confirmed and _rr and _rr.get("roon_disc"):
                cand_disc_nums.append(int(_rr["roon_disc"]))
        dir_disc_m = re.search(r"(?:\bDisc|\bCD|\bDisk)\s*0*(\d+)\b", os.path.basename(dp), re.I)
        if dir_disc_m:
            cand_disc_nums.append(int(dir_disc_m.group(1)))
        album_disc_total = max(cand_disc_counts + cand_disc_nums, default=1)
        album_is_multidisc = album_disc_total > 1 or bool(dir_disc_m)

        for f in flist:
            fid = f["id"]
            ftags = tags_by_file.get(fid, [])
            tr_rec = track_recon_by_file.get(fid)
            ac_fp = acoustid_by_file.get(fid)

            # Item 5B: Stage bit-exact lossless ALAC -> FLAC rewrap for lossless MP4/ALAC albums
            if (f.get("audio_format") or "").upper() == "MP4" and "ALAC" in (f.get("codec") or "").upper():
                target_rel = os.path.splitext(f["rel_path"])[0] + ".flac"
                dst.execute(
                    """
                    INSERT INTO proposed_alac_to_flac_conversions (
                        source_file_id, source_album_id, rel_path, abs_path, file_size, mtime_ns,
                        codec, sample_rate, bits_per_sample, target_rel_path,
                        verification_rule, action, review_decision
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'decoded_pcm_md5_must_match_bit_exact', 'rewrap_alac_to_flac_lossless', 'pending')
                    """,
                    (
                        fid, aid, f["rel_path"], f["abs_path"], f["file_size"], f["mtime_ns"],
                        f.get("codec") or "ALAC", f.get("sample_rate"), f.get("bits_per_sample"), target_rel,
                    ),
                )

            # A. Foreign-only FLAC tag & artwork promotion proposals + Item 4B foreign block strip plan!
            if f["audio_format"] == "FLAC" and f["native_tag_count"] == 0 and f["foreign_tag_count"] > 0:
                # Prefer foreign ID3 over foreign RIFF INFO when both exist!
                has_fid3 = any(t["tag_source"] in ("flac_foreign_aiff_id3", "flac_foreign_riff_id3") for t in ftags)
                preferred_sources = ("flac_foreign_aiff_id3", "flac_foreign_riff_id3") if has_fid3 else ("flac_foreign_riff_info",)
                promoted_by_key: dict[str, list[str]] = defaultdict(list)
                for t in ftags:
                    if t["is_foreign"] != 1 or t["tag_source"] not in preferred_sources:
                        continue
                    nk = t["normalized_key"]
                    val = clean_foreign_utf8_value(t["value_text"], nk, t["extra_json"])
                    if not val:
                        continue
                    if val not in promoted_by_key[nk]:
                        promoted_by_key[nk].append(val)

                for nk, vals in promoted_by_key.items():
                    if nk in ("itunnorm", "itunpgap", "itunes_cddb_ids"):
                        continue
                    if nk == "artist":
                        perf_str, fgn_credits = _normalize_artist_tokens("; ".join(vals))
                        if perf_str:
                            stage_tag(
                                f, aid, "ARTIST", "promote_from_foreign", None, perf_str,
                                f"Item 4B: promote clean UTF-8 {preferred_sources[0]} tag -> native FLAC Vorbis comment",
                                preferred_sources[0], 0.95, requires_review=1,
                            )
                        stage_production_credits(
                            f, aid, ftags, fgn_credits,
                            default_action="promote_from_foreign",
                            reason_template="Separated {role} credit from foreign ARTIST",
                            provenance=preferred_sources[0],
                            confidence=0.95,
                            requires_review=1,
                        )
                        continue
                    if nk in ("producer", "engineer", "arranger"):
                        role_k = nk.upper()
                        role_tokens = [p for v in vals for p in str(v).split(";")]
                        already_staged = staged_actions_by_file.get(fid, {}).get(role_k)
                        if already_staged and already_staged[0] != "remove_noise" and already_staged[1]:
                            role_tokens = str(already_staged[1]).split(";") + role_tokens
                        merged_fgn = "; ".join(dedup_preserve(role_tokens))
                        if merged_fgn:
                            stage_tag(
                                f, aid, role_k, "promote_from_foreign", None, merged_fgn,
                                f"Item 4B: promote clean UTF-8 {preferred_sources[0]} tag -> native FLAC Vorbis comment",
                                preferred_sources[0], 0.95, requires_review=1,
                            )
                        continue
                    if nk == "albumartist":
                        aa_str = _normalize_albumartist_value("; ".join(vals))
                        if aa_str:
                            stage_tag(
                                f, aid, "ALBUMARTIST", "promote_from_foreign", None, aa_str,
                                f"Item 4B: promote clean UTF-8 {preferred_sources[0]} tag -> native FLAC Vorbis comment",
                                preferred_sources[0], 0.95, requires_review=1,
                            )
                        continue
                    stage_tag(
                        f, aid, nk.upper(), "promote_from_foreign", None, "; ".join(vals),
                        f"Item 4B: promote clean UTF-8 {preferred_sources[0]} tag -> native FLAC Vorbis comment",
                        preferred_sources[0], 0.95, requires_review=1,
                    )

                # Stage foreign APIC cover art promotion
                for pic in foreign_pics_by_file.get(fid, []):
                    dst.execute(
                        """
                        INSERT INTO proposed_artwork_promotions (
                            source_file_id, source_album_id, rel_path, file_size, mtime_ns,
                            foreign_source, mime_type, picture_type_name, width, height,
                            byte_size, sha256, action, review_decision
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'promote_to_flac_picture', 'pending')
                        """,
                        (
                            fid, aid, f["rel_path"], f["file_size"], f["mtime_ns"],
                            pic["source"], pic["mime_type"], pic["picture_type_name"],
                            pic["width"], pic["height"], pic["byte_size"], pic["sha256"],
                        ),
                    )
                    artwork_staged_count += 1

                # Item 4B: Stage stripping of 'riff'/'aiff' foreign APPLICATION blocks AFTER native promotion
                f_app_blks = foreign_app_blocks_by_file.get(fid, [])
                if f_app_blks:
                    dst.execute(
                        """
                        INSERT INTO proposed_foreign_block_strips (
                            source_file_id, source_album_id, rel_path, abs_path, file_size, mtime_ns,
                            mode, app_ids_json, block_count, reclaimable_bytes, prerequisite,
                            action, review_decision
                        ) VALUES (?, ?, ?, ?, ?, ?, 'foreign_only', ?, ?, ?, 'after_native_vorbis_and_artwork_promotion', 'strip_foreign_application_blocks', 'pending')
                        """,
                        (
                            fid, aid, f["rel_path"], f["abs_path"], f["file_size"], f["mtime_ns"],
                            json.dumps(sorted({b["app_id"] for b in f_app_blks})),
                            len(f_app_blks),
                            sum(b["byte_size"] for b in f_app_blks),
                        ),
                    )

            # B. Hybrid FLAC selective foreign backfill + Item 4B foreign block strip plan!
            elif f["audio_format"] == "FLAC" and f["native_tag_count"] > 0 and f["foreign_tag_count"] > 0:
                nat_keys_f = {t["normalized_key"] for t in ftags if t["is_foreign"] == 0}
                for t in ftags:
                    if t["is_foreign"] != 1:
                        continue
                    nk = t["normalized_key"]
                    if nk in nat_keys_f:
                        continue
                    val = clean_foreign_utf8_value(t["value_text"], nk, t["extra_json"])
                    if not val:
                        continue
                    if nk in ("composer", "conductor", "copyright", "isrc", "discogs_release_id", "date", "genre", "style", "country", "discnumber"):
                        stage_tag(
                            f, aid, nk.upper(), "promote_from_foreign", None, val,
                            f"Item 4B: backfill missing clean UTF-8 Vorbis tag from {t['tag_source']}",
                            t["tag_source"], 0.90, requires_review=1,
                        )
                f_app_blks = foreign_app_blocks_by_file.get(fid, [])
                if f_app_blks:
                    dst.execute(
                        """
                        INSERT INTO proposed_foreign_block_strips (
                            source_file_id, source_album_id, rel_path, abs_path, file_size, mtime_ns,
                            mode, app_ids_json, block_count, reclaimable_bytes, prerequisite,
                            action, review_decision
                        ) VALUES (?, ?, ?, ?, ?, ?, 'native+foreign', ?, ?, ?, 'after_hybrid_backfill', 'strip_foreign_application_blocks', 'pending')
                        """,
                        (
                            fid, aid, f["rel_path"], f["abs_path"], f["file_size"], f["mtime_ns"],
                            json.dumps(sorted({b["app_id"] for b in f_app_blks})),
                            len(f_app_blks),
                            sum(b["byte_size"] for b in f_app_blks),
                        ),
                    )

            # C. Untagged audio track recovery (Title, TrackNumber, MB Recording ID from AcoustID / Track Alignment / Roon!)
            rtr_f = roon_track_by_file.get(fid)
            rtr_track_aligned = (
                roon_confirmed
                and rtr_f is not None
                and rtr_f.get("status") in ("matched", "title_diff", "missing_local_title")
                and rtr_f.get("match_method") in ("disc_track_pos", "track_pos", "title_match", "untagged_pos", "pos_cross_script")
                and (
                    not f["title"]
                    or rtr_f.get("match_method") == "pos_cross_script"
                    or (rtr_f.get("title_similarity") or 0) >= 0.45
                )
            )
            if not f["title"]:
                roon_rec_title = (
                    rtr_f["roon_clean_title"]
                    if (rtr_track_aligned and passes_script_guard(rtr_f.get("roon_clean_title"), is_asian))
                    else None
                )
                rec_title = (
                    (tr_rec["remote_title"] if tr_rec and tr_rec.get("remote_title") and passes_script_guard(tr_rec.get("remote_title"), is_asian) else None)
                    or roon_rec_title
                    or (ac_fp["mb_recording_title"] if ac_fp and ac_fp.get("mb_recording_title") else None)
                )
                if rec_title:
                    rec_src = (
                        tr_rec["source"]
                        if (tr_rec and tr_rec.get("remote_title") == rec_title)
                        else ("roon_verified" if rec_title == roon_rec_title else "acoustid")
                    )
                    stage_tag(
                        f, aid, "TITLE", "add", None, rec_title,
                        "Recovered missing TITLE from reconciled catalog / Roon / AcoustID",
                        rec_src, conf_val, requires_review=1,
                    )

            # Root causes (a)/(b): recover missing TRACKNUMBER and missing/garbage DISCNUMBER
            # unconditionally (even when TITLE is already present on disk), without overwriting
            # already-staged valid or promote_from_foreign rows from Sections A/B.
            staged_f = staged_actions_by_file.get(fid, {})
            staged_trk = staged_f.get("TRACKNUMBER")
            has_staged_valid_track = bool(
                staged_trk
                and staged_trk[0] != "remove_noise"
                and _parse_numeric_tag_int(staged_trk[1]) is not None
            )
            fn_dt_m = _FN_DISC_TRACK_RE.match(f["filename"] or "")
            fn_t_m = _FN_TRACK_RE.match(f["filename"] or "")
            if not (f.get("tracknumber") or "").strip() and not has_staged_valid_track:
                rec_track = (
                    (tr_rec.get("remote_track") if tr_rec and tr_rec.get("remote_track") else None)
                    or (rtr_f.get("roon_track") if rtr_track_aligned and rtr_f and rtr_f.get("roon_track") else None)
                )
                rec_track_src = (
                    tr_rec["source"]
                    if (tr_rec and tr_rec.get("remote_track"))
                    else ("roon_verified" if (rtr_track_aligned and rtr_f and rtr_f.get("roon_track")) else None)
                )
                if not rec_track:
                    if fn_dt_m and 1 <= int(fn_dt_m.group(1)) <= 20 and 1 <= int(fn_dt_m.group(2)) <= 999:
                        rec_track = int(fn_dt_m.group(2))
                        rec_track_src = "filename_prefix"
                    elif fn_t_m and 1 <= int(fn_t_m.group(1)) <= 999:
                        rec_track = int(fn_t_m.group(1))
                        rec_track_src = "filename_prefix"
                if rec_track:
                    stage_tag(
                        f, aid, "TRACKNUMBER", "add", None, str(rec_track),
                        "Recovered missing TRACKNUMBER from reconciled catalog / Roon / filename",
                        rec_track_src or "reconciled", conf_val, requires_review=1,
                    )

            raw_disc_str = (f.get("discnumber") or "").strip()
            parsed_disc_num = _parse_numeric_tag_int(raw_disc_str)
            is_garbage_disc = bool(raw_disc_str) and parsed_disc_num is None
            staged_disc = staged_f.get("DISCNUMBER")
            has_staged_valid_disc = bool(
                staged_disc
                and staged_disc[0] != "remove_noise"
                and _parse_numeric_tag_int(staged_disc[1]) is not None
            )
            if ((album_is_multidisc and not raw_disc_str) or is_garbage_disc) and not has_staged_valid_disc:
                rec_disc = (
                    (tr_rec.get("remote_disc") if tr_rec and tr_rec.get("remote_disc") else None)
                    or (rtr_f.get("roon_disc") if rtr_track_aligned and rtr_f and rtr_f.get("roon_disc") else None)
                    or (int(fn_dt_m.group(1)) if fn_dt_m and 1 <= int(fn_dt_m.group(1)) <= 20 else None)
                    or (int(dir_disc_m.group(1)) if dir_disc_m else None)
                    or (1 if is_garbage_disc and not album_is_multidisc else None)
                )
                if rec_disc:
                    rec_disc_src = (
                        tr_rec["source"]
                        if (tr_rec and tr_rec.get("remote_disc"))
                        else ("roon_verified" if (rtr_track_aligned and rtr_f and rtr_f.get("roon_disc")) else "path_or_filename")
                    )
                    disc_val = (
                        f"{rec_disc}/{album_disc_total}"
                        if (f.get("audio_format") or "").upper() == "DSF" and album_disc_total > 1
                        else str(rec_disc)
                    )
                    stage_tag(
                        f, aid, "DISCNUMBER", "update" if raw_disc_str else "add",
                        f.get("discnumber") if raw_disc_str else None, disc_val,
                        "Recovered missing/garbage DISCNUMBER for release (prevents track interleaving)",
                        rec_disc_src, conf_val, requires_review=1,
                    )
            if ac_fp and ac_fp.get("acoustid_id"):
                if not any(t["normalized_key"] == "acoustid_id" for t in ftags):
                    stage_tag(
                        f, aid, "ACOUSTID_ID", "add", None, ac_fp["acoustid_id"],
                        f"Acoustic Chromaprint match (score={ac_fp['acoustid_score']})",
                        "acoustid", ac_fp["acoustid_score"], requires_review=0,
                    )
            rec_mbid = (
                (tr_rec["remote_recording_id"] if tr_rec and tr_rec["source"] in ("musicbrainz", "acoustid") else None)
                or (ac_fp["mb_recording_id"] if ac_fp else None)
            )
            if rec_mbid and not f["musicbrainz_trackid"]:
                stage_tag(
                    f, aid, "MUSICBRAINZ_TRACKID", "add", None, rec_mbid,
                    "Add reconciled MusicBrainz Recording MBID",
                    prov_label, conf_val, requires_review=needs_rev_global,
                )

            # D. Per-file Rule #3 + User Decision #2 (Performers in ARTIST / ALBUMARTIST, preferring Roon; per-track Composer in COMPOSER)
            f_role = separate_performers_and_composers(
                f["artist"], f["albumartist"], f["composer"], f["album"], dp,
                fallback_remote_artist, is_classical,
                allow_album_path_inference=False,
            )
            prop_artist_val, artist_prod_credits = _normalize_artist_tokens(f_role["proposed_artist"])
            if prop_artist_val and (prop_artist_val != (f["artist"] or "")):
                stage_tag(
                    f, aid, "ARTIST", "update" if f["artist"] else "add",
                    f["artist"], prop_artist_val,
                    "Rule 3: performers strictly in ARTIST (" + ("; ".join(f_role["notes"]) or "normalized") + ")",
                    "artist_composer_policy", conf_val, requires_review=1,
                )
            stage_production_credits(
                f, aid, ftags, artist_prod_credits,
                default_action="add",
                reason_template="Rule 3: separate leaked {role} credit from ARTIST",
                provenance="artist_composer_policy",
                confidence=0.96,
                requires_review=1,
            )
            if prop_albumartist and (prop_albumartist != (f["albumartist"] or "")):
                if albumartist_provenance == "orchestral_policy_option1":
                    aa_reason = "Option 1 orchestral standard: consistent Conductor / Orchestra (or Soloist / Conductor / Orchestra)"
                elif albumartist_provenance == "chamber_coperformer_preserved":
                    aa_reason = "Rule 3: preserve chamber/duo co-performers & ensembles in clean ` / ` ALBUMARTIST format"
                elif albumartist_provenance == "roon_preferred_albumartist":
                    aa_reason = "Rule 3 + Prefer Roon: concise performer-first ALBUMARTIST from verified Roon Core"
                else:
                    aa_reason = "Rule 3: performers strictly in ALBUMARTIST"
                stage_tag(
                    f, aid, "ALBUMARTIST", "update" if f["albumartist"] else "add",
                    f["albumartist"], prop_albumartist,
                    aa_reason,
                    albumartist_provenance,
                    0.96 if albumartist_provenance in ("orchestral_policy_option1", "chamber_coperformer_preserved", "roon_preferred_albumartist") else conf_val,
                    requires_review=1,
                )
            f_comp, f_comp_prov, f_comp_reason = resolve_track_composer(
                f, alb, f_role, rtr_f, rtr_track_aligned, tr_rec,
                prop_albumartist, album_single_composer_safe, is_classical,
            )
            f_comp = _normalize_entity_field(f_comp)
            if f["composer"] and f["composer"].strip().lower() in GARBAGE_VALUES and not f_comp:
                stage_tag(
                    f, aid, "COMPOSER", "remove_noise", f["composer"], None,
                    "Rule 3: remove garbage COMPOSER placeholder",
                    "artist_composer_policy", 0.99, requires_review=1,
                )
            elif f_comp and (f_comp != (f["composer"] or "")):
                stage_tag(
                    f, aid, "COMPOSER", "update" if f["composer"] else "add",
                    f["composer"], f_comp,
                    f_comp_reason,
                    f_comp_prov or "artist_composer_policy",
                    0.95 if f_comp_prov == "roon_track_credits" else conf_val,
                    requires_review=1,
                )
            eff_track_comp = f_comp or (None if (f["composer"] and f["composer"].strip().lower() in GARBAGE_VALUES) else _normalize_entity_field(f["composer"]))
            if eff_track_comp:
                for cp_tok in re.split(r"[;\n]+", eff_track_comp):
                    cp_clean = cp_tok.strip()
                    if cp_clean and cp_clean not in album_track_composers:
                        album_track_composers.append(cp_clean)
            f_cond, f_cond_prov, f_cond_reason = resolve_track_conductor(
                f, f_role, rtr_f, rtr_track_aligned, roon_confirmed, tr_rec, orch_plan, is_classical,
            )
            f_cond = _normalize_entity_field(f_cond)
            cur_cond_raw = f["conductor"]
            cur_cond_stripped = (cur_cond_raw or "").strip() or None
            if f_cond and f_cond != (cur_cond_raw or ""):
                stage_tag(
                    f, aid, "CONDUCTOR", "update" if cur_cond_stripped else "add",
                    cur_cond_raw if cur_cond_stripped else None, f_cond,
                    f_cond_reason,
                    f_cond_prov or "orchestral_policy_option1", 0.95, requires_review=1,
                )
            elif cur_cond_raw is not None and cur_cond_stripped is None and not f_cond:
                stage_tag(
                    f, aid, "CONDUCTOR", "remove_noise",
                    cur_cond_raw, None,
                    "Audit hygiene: remove whitespace-only CONDUCTOR noise",
                    "audit_hygiene", 0.99, requires_review=1,
                )

            # E. Per-file Rule #2 (DATE = release/reissue, ORIGINALDATE = original recording/release)
            if prop_date and prop_date != (f["date"] or ""):
                stage_tag(
                    f, aid, "DATE", "update" if f["date"] else "add",
                    f["date"], prop_date,
                    f"Rule 2 (DATE=release/reissue): {date_note}",
                    prov_label, conf_val, requires_review=1 if f["date"] else needs_rev_global,
                )
            if prop_orig_date and prop_orig_date != (f["originaldate"] or ""):
                stage_tag(
                    f, aid, "ORIGINALDATE", "update" if f["originaldate"] else "add",
                    f["originaldate"], prop_orig_date,
                    f"Rule 2 (ORIGINALDATE=original recording/release): {orig_note}",
                    prov_label, conf_val, requires_review=1,
                )

            # F. Per-file Album & Release Identifiers (ALBUM, LABEL, CATALOGNUMBER, BARCODE, GENRE, MBID, DISCOGS)
            if prop_album and not f["album"]:
                stage_tag(f, aid, "ALBUM", "add", None, prop_album, album_title_reason, album_title_prov if album_title_prov != "local_kept" else prov_label, conf_val, requires_review=needs_rev_global)
            elif prop_album and album_title_prov != "local_kept" and prop_album != (f["album"] or ""):
                stage_tag(f, aid, "ALBUM", "update", f["album"], prop_album, album_title_reason, album_title_prov, 0.92, requires_review=1)
            if prop_label and not f["label"]:
                stage_tag(f, aid, "LABEL", "add", None, prop_label, "Add reconciled record label", prov_label, conf_val, requires_review=needs_rev_global)
            elif prop_label and f["label"] and canonicalize_label_name(f["label"]) == prop_label and prop_label != f["label"]:
                stage_tag(f, aid, "LABEL", "update", f["label"], prop_label, f"Canonicalize label '{f['label']}' -> '{prop_label}'", "audit_hygiene", 0.98, requires_review=0)

            clean_f_catno = sanitize_catalognumber(f["catalognumber"])
            if prop_catno and not clean_f_catno:
                stage_tag(
                    f, aid, "CATALOGNUMBER", "update" if f["catalognumber"] else "add",
                    f["catalognumber"] if f["catalognumber"] else None, prop_catno,
                    "Add/replace reconciled catalog number", prov_label, conf_val, requires_review=needs_rev_global,
                )
            elif f["catalognumber"] is not None and clean_f_catno is None and not prop_catno:
                stage_tag(
                    f, aid, "CATALOGNUMBER", "remove_noise",
                    f["catalognumber"], None,
                    "Audit hygiene: remove placeholder CATALOGNUMBER noise",
                    "audit_hygiene", 0.99, requires_review=1,
                )

            clean_f_barcode = sanitize_barcode(f["barcode"])
            if prop_barcode and not clean_f_barcode:
                stage_tag(
                    f, aid, "BARCODE", "update" if f["barcode"] else "add",
                    f["barcode"] if f["barcode"] else None, prop_barcode,
                    "Add/replace reconciled barcode/UPC", prov_label, conf_val, requires_review=needs_rev_global,
                )

            f_genre_raw = f["genre"]
            f_genre_clean = (f_genre_raw or "").strip()
            f_genre_norm = normalize_genre(f_genre_raw)
            if prop_genre and not f_genre_norm:
                stage_tag(
                    f, aid, "GENRE", "update" if f_genre_clean else "add",
                    f_genre_raw if f_genre_clean else None, prop_genre,
                    "Add/clean GENRE from reconciled catalog / library majority",
                    prov_label, conf_val, requires_review=1,
                )
            elif prop_genre and genre_norm_reason and prop_genre != f_genre_raw:
                stage_tag(
                    f, aid, "GENRE", "update",
                    f_genre_raw, prop_genre,
                    genre_norm_reason,
                    "genre_majority_alignment", 0.96, requires_review=1,
                )
            elif f_genre_norm and f_genre_norm != (f_genre_raw or ""):
                stage_tag(
                    f, aid, "GENRE", "update",
                    f_genre_raw, f_genre_norm,
                    f"Normalize GENRE '{f_genre_raw}' -> '{f_genre_norm}'",
                    "genre_normalization", 0.96, requires_review=1,
                )
            if prop_mb_id and not f["musicbrainz_albumid"]:
                stage_tag(f, aid, "MUSICBRAINZ_ALBUMID", "add", None, prop_mb_id, "Add verified MusicBrainz Release MBID", prov_label, conf_val, requires_review=needs_rev_global)
            if prop_dc_url and not f["discogs_release_id"]:
                m_dc = DISCOGS_URL_ID_RE.search(prop_dc_url)
                if m_dc and m_dc.group(1) == "release":
                    stage_tag(f, aid, "DISCOGS_RELEASE_ID", "add", None, m_dc.group(2), "Add reconciled Discogs Release ID", "discogs_or_mb", conf_val, requires_review=needs_rev_global)

            # F2. Per-file Unicode & field hygiene for any unstaged dirty local values
            file_staged = staged_actions_by_file.get(fid, {})
            for tk, col_name in (
                ("TITLE", "title"),
                ("ALBUM", "album"),
                ("ALBUMARTIST", "albumartist"),
                ("ARTIST", "artist"),
                ("COMPOSER", "composer"),
                ("CONDUCTOR", "conductor"),
                ("LABEL", "label"),
            ):
                if tk in file_staged:
                    continue
                raw_v = f.get(col_name)
                if not raw_v:
                    continue
                if tk == "ARTIST":
                    cleaned_v, extra_creds = _normalize_artist_tokens(raw_v)
                    stage_production_credits(
                        f, aid, ftags, extra_creds,
                        default_action="add",
                        reason_template="Audit hygiene: separate leaked {role} credit from ARTIST",
                        provenance="audit_hygiene",
                        confidence=0.96,
                        requires_review=1,
                    )
                elif tk == "ALBUMARTIST":
                    cleaned_v = _normalize_albumartist_value(raw_v)
                elif tk in ("COMPOSER", "CONDUCTOR"):
                    cleaned_v = _normalize_entity_field(raw_v)
                elif tk == "LABEL":
                    cleaned_v = canonicalize_label_name(raw_v)
                else:
                    cleaned_v = clean_unicode_text(str(raw_v))
                if cleaned_v and cleaned_v != raw_v:
                    stage_tag(
                        f, aid, tk, "update", raw_v, cleaned_v,
                        f"Audit hygiene (Unicode/canonicalization) on {tk}",
                        "audit_hygiene", 0.98, requires_review=1,
                    )

            for tk, col_name, fn_san in (
                ("CATALOGNUMBER", "catalognumber", sanitize_catalognumber),
                ("BARCODE", "barcode", sanitize_barcode),
                ("DATE", "date", sanitize_date),
                ("ORIGINALDATE", "originaldate", sanitize_date),
                ("GENRE", "genre", normalize_genre),
            ):
                if tk in file_staged:
                    continue
                raw_v = f.get(col_name)
                if not raw_v:
                    continue
                san_v = fn_san(raw_v)
                if san_v and san_v != raw_v:
                    stage_tag(
                        f, aid, tk, "update", raw_v, san_v,
                        f"Audit hygiene ({tk} normalization)",
                        "audit_hygiene", 0.98, requires_review=0 if tk in ("BARCODE", "CATALOGNUMBER") else 1,
                    )

            for tk in ("WORK", "PART", "SECTION", "GROUPING", "MOVEMENTNAME"):
                if tk in file_staged:
                    continue
                raw_vals = [
                    t["value_text"]
                    for t in ftags
                    if t["is_foreign"] == 0 and t["normalized_key"] == tk.lower() and t["value_text"]
                ]
                if not raw_vals:
                    continue
                raw_v = "; ".join(raw_vals)
                cleaned_v = clean_unicode_text(raw_v)
                if cleaned_v and cleaned_v != raw_v:
                    stage_tag(
                        f, aid, tk, "update", raw_v, cleaned_v,
                        f"Audit hygiene (Unicode/whitespace) on {tk}",
                        "audit_hygiene", 0.98, requires_review=1,
                    )

            # G. Rule #6 + User Decision #1/#3: Dual-Compatible Classical Schema (Roon WORK/SECTION/PART + Apple/Picard MOVEMENTNAME/NUMBER/TOTAL/GROUPING)
            if is_classical:
                ex_work = next((t["value_text"] for t in ftags if t["normalized_key"] == "work"), None)
                ex_section = next((t["value_text"] for t in ftags if t["normalized_key"] == "section"), None)
                ex_part = next((t["value_text"] for t in ftags if t["normalized_key"] == "part"), None)
                ex_grp = next((t["value_text"] for t in ftags if t["normalized_key"] == "grouping"), None)
                ex_sub = next((t["value_text"] for t in ftags if t["normalized_key"] == "subtitle"), None)
                ex_mvt_name = next((t["value_text"] for t in ftags if t["normalized_key"] in ("movementname", "movement")), None)
                ex_mvt_num = next((t["value_text"] for t in ftags if t["normalized_key"] == "movementnumber"), None)
                ex_mvt_tot = next((t["value_text"] for t in ftags if t["normalized_key"] == "movementtotal"), None)
                # Use reconciled title if file is untagged
                eff_title = (
                    f["title"]
                    or (tr_rec["remote_title"] if tr_rec else None)
                    or (rtr_f["roon_clean_title"] if (rtr_track_aligned and passes_script_guard(rtr_f.get("roon_clean_title"), is_asian)) else None)
                )
                has_short_title = is_short_title(f["title"], ex_work, ex_part, ex_section)
                if has_short_title:
                    eff_title = f"{ex_work}: {ex_part}"
                wp = parse_classical_track_work_part(
                    eff_title, prop_album, dp, f_comp or f["composer"], ex_work, ex_section, ex_part
                )
                wp["work_source"] = "classical_work_parser"

                # Prefer verified Roon WORK / MOVEMENT over heuristic parser when aligned & script-consistent!
                roon_w_raw = (rtr_f.get("roon_work") or "").strip() if rtr_f else ""
                roon_m_raw = (rtr_f.get("roon_movement") or "").strip() if rtr_f else ""
                roon_work_verified = (
                    rtr_track_aligned
                    and bool(roon_w_raw)
                    and passes_script_guard(roon_w_raw, is_asian)
                    and not is_dead_composer(roon_w_raw)
                    and wp["title_pattern"] != "non_musical_interlude"
                )
                if roon_work_verified:
                    wp["proposed_work"] = roon_w_raw
                    wp["work_source"] = "roon_verified"
                    m_cat_r = CATALOG_ID_RE.search(roon_w_raw)
                    if m_cat_r:
                        wp["proposed_work_catalog_id"] = m_cat_r.group(1)

                    # Guard movement adoption: require positional alignment, high title similarity,
                    # bare/inverted/untagged rescue, OR direct movement-text similarity (prevents
                    # swapping movements on reordered multi-movement works like Stravinsky [153]!)
                    if roon_m_raw and passes_script_guard(roon_m_raw, is_asian):
                        rm_parsed = parse_roon_movement_fields(roon_m_raw)
                        heur_mvt = (wp.get("proposed_movement_name") or "").strip()
                        mvt_sim = (
                            SequenceMatcher(
                                None,
                                strip_accents_lower(heur_mvt),
                                strip_accents_lower(rm_parsed["mvt_name"] or roon_m_raw),
                            ).ratio()
                            if heur_mvt
                            else 0.0
                        )
                        mvt_verified = (
                            rtr_f.get("match_method") in ("disc_track_pos", "track_pos", "untagged_pos")
                            or (rtr_f.get("title_similarity") or 0) >= 0.65
                            or wp["title_pattern"] in ("bare_movement_no_work", "inverted_bracket_work", "untagged_no_title")
                            or mvt_sim >= 0.50
                        )
                        if mvt_verified:
                            if rm_parsed["section"] and not wp.get("proposed_section"):
                                wp["proposed_section"] = rm_parsed["section"]
                            if rm_parsed["mvt_num"] is not None:
                                wp["proposed_movement_number"] = rm_parsed["mvt_num"]
                                if rm_parsed["style"]:
                                    wp["numbering_style"] = rm_parsed["style"]
                            if rm_parsed["mvt_name"]:
                                wp["proposed_movement_name"] = rm_parsed["mvt_name"]
                    wp["parse_confidence"] = "high"

                # Script-consistency guard on heuristic WORK (e.g., Korean prefix baked into Western Schubert track)
                if not is_asian and wp.get("proposed_work") and NON_WESTERN_SCRIPT_RE.search(wp["proposed_work"]):
                    if wp.get("proposed_movement_name") and passes_script_guard(wp["proposed_movement_name"], False):
                        wp["proposed_work"] = wp["proposed_movement_name"]
                        wp["proposed_movement_name"] = None
                    elif rtr_f and passes_script_guard(rtr_f.get("roon_clean_title"), False):
                        wp["proposed_work"] = rtr_f["roon_clean_title"]
                        wp["proposed_movement_name"] = None

                wp["existing_work"] = ex_work
                wp["existing_section"] = ex_section
                wp["existing_part"] = ex_part
                wp["existing_grouping"] = ex_grp
                wp["existing_subtitle"] = ex_sub
                wp["existing_mvt_name"] = ex_mvt_name
                wp["existing_mvt_num"] = ex_mvt_num
                wp["existing_mvt_tot"] = ex_mvt_tot
                classical_parsed_rows.append((f, wp))

        # Post-process classical works across this album to compute MOVEMENTTOTAL & inconsistent numbering!
        classical_issue_cnt = 0
        if is_classical and classical_parsed_rows:
            # Root cause (c): sort by numeric (disc_num, track_num, filename) before grouping & numbering movements
            classical_parsed_rows.sort(
                key=lambda item: _numeric_track_sort_key(
                    item[0],
                    staged_tags_by_file.get(item[0]["id"], {}),
                    track_recon_by_file.get(item[0]["id"]),
                )
            )
            # Group contiguous tracks sharing the same normalized proposed_work
            work_groups: list[list[tuple[dict[str, Any], dict[str, Any]]]] = []
            for item in classical_parsed_rows:
                w_key = strip_accents_lower(item[1]["proposed_work"])
                if work_groups and w_key and strip_accents_lower(work_groups[-1][0][1]["proposed_work"]) == w_key:
                    work_groups[-1].append(item)
                else:
                    work_groups.append([item])

            styles_in_album = {wp["numbering_style"] for _, wp in classical_parsed_rows if wp["numbering_style"]}
            inconsistent_num = 1 if len(styles_in_album) > 1 else 0
            distinct_works = {strip_accents_lower(wp["proposed_work"]) for _, wp in classical_parsed_rows if wp["proposed_work"]}
            is_multi_work = len(distinct_works) > 1

            for grp in work_groups:
                has_mvts = any(wp["proposed_movement_number"] is not None or wp["proposed_movement_name"] for _, wp in grp)
                mvt_total = len(grp) if (len(grp) > 1 and has_mvts) else None
                if mvt_total:
                    prelim_nums = [
                        wp["proposed_movement_number"] if wp["proposed_movement_number"] is not None else idx
                        for idx, (_, wp) in enumerate(grp, start=1)
                    ]
                    if len(set(prelim_nums)) < len(prelim_nums):
                        prelim_nums = list(range(1, len(grp) + 1))
                    for (_, wp), new_num in zip(grp, prelim_nums):
                        wp["proposed_movement_number"] = new_num
                for f, wp in grp:
                    wp["proposed_movement_total"] = mvt_total
                    if inconsistent_num and "inconsistent_numbering_in_album" not in wp["issues"]:
                        wp["issues"].append("inconsistent_numbering_in_album")
                    if is_multi_work and wp["title_pattern"] == "bare_movement_no_work":
                        wp["issues"].append("multi_work_album_bare_movement_risk")
                    if wp["issues"] and wp["issues"] != ["non_musical_track"]:
                        classical_issue_cnt += 1

                    # Format dual-compatible Roon (SECTION + PART) & Apple/Picard (MOVEMENTNAME + NUMBER/TOTAL + GROUPING)
                    roon_part, apple_mvt_name, grp_val = format_dual_classical_fields(
                        wp["proposed_work"],
                        wp["proposed_section"],
                        wp["proposed_movement_number"],
                        wp["proposed_movement_name"],
                    )
                    wp["proposed_part"] = roon_part
                    wp["proposed_movement_name"] = apple_mvt_name

                    clean_title = wp["proposed_work"]
                    if clean_title and roon_part:
                        if wp["proposed_section"]:
                            clean_title = f"{clean_title} — {wp['proposed_section']}: {roon_part}"
                        else:
                            clean_title = f"{clean_title}: {roon_part}"

                    rtr = roon_track_by_file.get(f["id"])
                    dst.execute(
                        """
                        INSERT INTO classical_work_part_issues (
                            source_file_id, source_album_id, dir_path, rel_path, filename, classical_epoch,
                            current_title, current_composer, current_work, current_section, current_part,
                            current_grouping, current_subtitle, title_pattern, issue_flags_json,
                            severity, proposed_work, proposed_work_catalog_id, proposed_section, proposed_part,
                            proposed_movement_number, proposed_movement_total, proposed_movement_name,
                            proposed_grouping, proposed_clean_title,
                            roon_clean_title, roon_work, roon_movement, roon_credits,
                            parse_confidence, review_decision
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'pending')
                        """,
                        (
                            f["id"], aid, dp, f["rel_path"], f["filename"], alb["classical_epoch"],
                            f["title"], f["composer"], wp["existing_work"], wp["existing_section"], wp["existing_part"],
                            wp["existing_grouping"], wp["existing_subtitle"], wp["title_pattern"],
                            json.dumps(wp["issues"]), wp["severity"],
                            wp["proposed_work"], wp["proposed_work_catalog_id"], wp["proposed_section"], roon_part,
                            wp["proposed_movement_number"], wp["proposed_movement_total"],
                            apple_mvt_name, grp_val, clean_title,
                            rtr["roon_clean_title"] if rtr else None,
                            rtr["roon_work"] if rtr else None,
                            rtr["roon_movement"] if rtr else None,
                            rtr["roon_credits"] if rtr else None,
                            wp["parse_confidence"],
                        ),
                    )

                    # Stage dual-compatible Roon + Apple/Picard tags in proposed_file_tags (human review required!)
                    wp_prov = wp.get("work_source", "classical_work_parser")
                    wp_conf = 0.95 if wp_prov == "roon_verified" else (0.90 if wp["parse_confidence"] == "high" else 0.65)
                    wp_tag_note = "verified Roon WORK/MOVEMENT" if wp_prov == "roon_verified" else wp["title_pattern"]
                    if wp["proposed_work"] and not wp["existing_work"]:
                        stage_tag(
                            f, aid, "WORK", "add", None, wp["proposed_work"],
                            f"Rule 6 classical WORK — Roon + Apple/Picard ({wp_tag_note})",
                            wp_prov, wp_conf, requires_review=1,
                        )
                    if wp["proposed_section"] and not wp["existing_section"]:
                        stage_tag(
                            f, aid, "SECTION", "add", None, wp["proposed_section"],
                            f"Rule 6 classical 3-level SECTION (Act/Book/Part) — Roon ({wp_tag_note})",
                            wp_prov, wp_conf, requires_review=1,
                        )
                    if roon_part and not wp["existing_part"]:
                        stage_tag(
                            f, aid, "PART", "add", None, roon_part,
                            f"Rule 6 classical numbered movement PART — Roon ({wp_tag_note})",
                            wp_prov, wp_conf, requires_review=1,
                        )
                    if wp["proposed_movement_number"] is not None and not wp["existing_mvt_num"]:
                        stage_tag(
                            f, aid, "MOVEMENTNUMBER", "add", None, str(wp["proposed_movement_number"]),
                            f"Rule 6 classical movement index — Apple/Picard ({wp_tag_note})",
                            wp_prov, wp_conf, requires_review=1,
                        )
                    if wp["proposed_movement_total"] is not None and not wp["existing_mvt_tot"]:
                        stage_tag(
                            f, aid, "MOVEMENTTOTAL", "add", None, str(wp["proposed_movement_total"]),
                            "Rule 6 contiguous movement count — Apple/Picard",
                            wp_prov, wp_conf, requires_review=1,
                        )
                    elif (
                        wp["proposed_movement_total"] is not None
                        and wp["existing_mvt_tot"]
                        and str(wp["proposed_movement_total"]) != str(wp["existing_mvt_tot"]).strip()
                    ):
                        stage_tag(
                            f, aid, "MOVEMENTTOTAL", "update", wp["existing_mvt_tot"], str(wp["proposed_movement_total"]),
                            "Rule 6 contiguous movement count correction — Apple/Picard",
                            wp_prov, wp_conf, requires_review=1,
                        )
                    if apple_mvt_name and not wp["existing_mvt_name"]:
                        stage_tag(
                            f, aid, "MOVEMENTNAME", "add", None, apple_mvt_name,
                            f"Rule 6 classical unnumbered movement name — Apple/Picard ({wp_tag_note})",
                            wp_prov, wp_conf, requires_review=1,
                        )
                    if grp_val and not wp["existing_grouping"]:
                        stage_tag(
                            f, aid, "GROUPING", "add", None, grp_val,
                            f"Rule 6 classical GROUPING (legacy Work — Section) ({wp_tag_note})",
                            wp_prov, wp_conf, requires_review=1,
                        )

                    # Item #2 (2B-safe): Targeted classical TITLE cleanup ONLY on 3 unambiguous defect buckets
                    raw_cur_title = (f["title"] or "").strip()
                    if raw_cur_title and not has_short_title:
                        if wp["title_pattern"] == "inverted_bracket_work" and clean_title and clean_title != raw_cur_title:
                            stage_tag(
                                f, aid, "TITLE", "update", f["title"], clean_title,
                                "Item 2 (2B-safe): unwrap inverted 'Movement [Work]' bracket TITLE",
                                wp_prov, wp_conf, requires_review=1,
                            )
                        elif (
                            wp["title_pattern"] == "bare_movement_no_work"
                            and wp_prov == "roon_verified"
                            and roon_part
                            and not roon_part.startswith("[Excerpt]")
                            and not re.search(r"\bfor\s+(?:strings|clarinet|violin|piano|cello|orchestra|organ|flute|oboe)\b", raw_cur_title, re.I)
                            and clean_title
                            and clean_title != raw_cur_title
                        ):
                            stage_tag(
                                f, aid, "TITLE", "update", f["title"], clean_title,
                                "Item 2 (2B-safe): expand bare movement TITLE using verified Roon WORK/PART",
                                "roon_verified", 0.95, requires_review=1,
                            )
                        elif "composer_prefix_in_title" in wp["issues"] and not short_titles:  # short titles start with the composer
                            m_strip = COMPOSER_PREFIX_RE.match(raw_cur_title)
                            if m_strip and is_dead_composer(m_strip.group(1)):
                                stripped_t = m_strip.group(2).strip()
                                # Script-consistency guard (e.g., track with baked-in Korean prefix on Western Schubert)
                                if not is_asian and NON_WESTERN_SCRIPT_RE.search(stripped_t):
                                    if wp["proposed_work"] and passes_script_guard(wp["proposed_work"], False):
                                        stripped_t = clean_title if (clean_title and passes_script_guard(clean_title, False)) else wp["proposed_work"]
                                if len(stripped_t) >= 3 and stripped_t != raw_cur_title and passes_script_guard(stripped_t, is_asian):
                                    stage_tag(
                                        f, aid, "TITLE", "update", f["title"], stripped_t,
                                        "Item 2 (2B-safe): minimal strip of redundant composer prefix from TITLE (stored in COMPOSER)",
                                        "classical_title_2b_safe", 0.95, requires_review=1,
                                    )

            bare_cnt = sum(1 for _, wp in classical_parsed_rows if wp["title_pattern"] == "bare_movement_no_work")
            cp_cnt = sum(1 for _, wp in classical_parsed_rows if "composer_prefix_in_title" in wp["issues"])
            mono_cnt = sum(1 for _, wp in classical_parsed_rows if "monolithic_title_unsplit" in wp["issues"])
            tl_cnt = sum(1 for _, wp in classical_parsed_rows if wp["title_pattern"] == "three_level_work_part_mvt")
            inv_cnt = sum(1 for _, wp in classical_parsed_rows if wp["title_pattern"] == "inverted_bracket_work")
            unt_cnt = sum(1 for _, wp in classical_parsed_rows if wp["title_pattern"] == "untagged_no_title")
            mc_cnt = sum(1 for _, wp in classical_parsed_rows if "missing_composer" in wp["issues"] or "garbage_composer" in wp["issues"])
            ex_w_cnt = sum(1 for _, wp in classical_parsed_rows if wp["existing_work"])

            if unt_cnt:
                rec_text = "Restore untagged classical titles from AcoustID/MusicBrainz, then populate WORK/MOVEMENT tags."
            elif bare_cnt:
                rec_text = "CRITICAL: Bare movement titles lack work names; populate WORK + GROUPING from album/catalog before playback grouping."
            elif inv_cnt:
                rec_text = "Unwrap inverted 'Movement [Work]' bracket syntax into dedicated WORK + MOVEMENTNAME tags."
            elif tl_cnt:
                rec_text = "Split 3-level 'Work / Book-Part / Movement' hierarchy into WORK, SECTION (Roon), PART (Roon), MOVEMENTNUMBER, and MOVEMENTNAME (Apple/Picard)."
            elif cp_cnt:
                rec_text = "Strip baked-in composer prefixes from TITLE into COMPOSER and populate WORK + MOVEMENTNAME."
            elif mono_cnt:
                rec_text = "Split monolithic 'Work: Movement' TITLEs into WORK + MOVEMENTNUMBER + MOVEMENTNAME (+ GROUPING)."
            else:
                rec_text = "Populate standalone WORK tag (+ COMPOSER if missing) for consistent classical library browsing."

            if bare_cnt or inv_cnt or tl_cnt:
                album_issues.append("classical_work_part_high_priority")
            elif classical_issue_cnt:
                album_issues.append("classical_missing_work_part")

            dst.execute(
                """
                INSERT INTO classical_work_part_album_summary (
                    source_album_id, dir_path, classical_epoch, track_count,
                    tracks_with_existing_work, tracks_with_issues, distinct_proposed_works,
                    bare_movement_tracks, composer_prefix_tracks, monolithic_tracks,
                    three_level_tracks, inverted_bracket_tracks, untagged_tracks,
                    missing_composer_tracks, numbering_styles, inconsistent_numbering,
                    primary_recommendation
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    aid, dp, alb["classical_epoch"], len(classical_parsed_rows),
                    ex_w_cnt, classical_issue_cnt, len(distinct_works),
                    bare_cnt, cp_cnt, mono_cnt, tl_cnt, inv_cnt, unt_cnt, mc_cnt,
                    ", ".join(sorted(styles_in_album)) if styles_in_album else None,
                    inconsistent_num, rec_text,
                ),
            )

        # Summarize album-level proposed_composer from actual resolved per-track composers
        if album_track_composers:
            prop_composer = _normalize_entity_field("; ".join(album_track_composers))
        else:
            prop_composer = None

        # Count staged tag changes for this album
        tag_chg_cnt = dst.execute(
            "SELECT COUNT(*) FROM proposed_file_tags WHERE source_album_id = ?", (aid,)
        ).fetchone()[0]

        # Assign human review priority
        if (
            alb["tag_origin"] in ("untagged", "foreign_only")
            or (alb["swapped_composer_prob"] or 0) >= 0.70
            or "classical_work_part_high_priority" in album_issues
        ):
            priority = "P0_critical"
        elif gate == "manual_or_unmatched" or "date_split_reissue_vs_original" in album_issues:
            priority = "P1_high"
        elif tag_chg_cnt > 0:
            priority = "P2_medium"
        else:
            priority = "P3_low"

        # Determine album rollout_phase under Item 5B
        album_phases = {classify_file_rollout(f.get("audio_format"), f.get("codec"))[0] for f in flist}
        album_rollout_phase = next(iter(album_phases)) if len(album_phases) == 1 else "phase2_mixed"

        dst.execute(
            """
            INSERT INTO proposed_albums (
                source_album_id, dir_path, track_count, formats, rollout_phase, tag_origin,
                primary_genre_category, classical_epoch, enrichment_gate,
                adjudicated_source, adjudicated_confidence, auto_enrich_safe_prob,
                local_tag_quality_score, review_priority, review_status, issues_json,
                local_album, proposed_album, local_albumartist, proposed_albumartist,
                local_composer, proposed_composer, local_date, proposed_date, date_rule_note,
                local_originaldate, proposed_originaldate, originaldate_rule_note,
                local_label, proposed_label, local_catno, proposed_catno,
                local_barcode, proposed_barcode, local_genre, proposed_genre,
                local_mb_albumid, proposed_mb_albumid, local_discogs_url, proposed_discogs_url,
                roon_title, roon_artist, roon_track_count, roon_same_release_prob,
                proposed_tag_change_count, proposed_artwork_count, classical_work_issue_count
            ) VALUES (
                ?, ?, ?, ?, ?, ?,
                ?, ?, ?,
                ?, ?, ?,
                ?, ?, 'pending_review', ?,
                ?, ?, ?, ?,
                ?, ?, ?, ?, ?,
                ?, ?, ?,
                ?, ?, ?, ?,
                ?, ?, ?, ?,
                ?, ?, ?, ?,
                ?, ?, ?, ?,
                ?, ?, ?
            )
            """,
            (
                aid, dp, alb["track_count"], alb["formats"], album_rollout_phase, alb["tag_origin"],
                alb["primary_genre_category"], alb["classical_epoch"], gate,
                adj_src, alb["best_catalog_confidence"], safe_p,
                alb["local_tag_quality_score"], priority, json.dumps(list(dict.fromkeys(album_issues))),
                alb["local_album"], prop_album, alb["local_albumartist"], prop_albumartist,
                alb["local_composer"], prop_composer, curr_date, prop_date, date_note,
                curr_orig_date, prop_orig_date, orig_note,
                alb["local_label"], prop_label, alb["local_catno"], prop_catno,
                alb["local_barcode"], prop_barcode, alb["local_genre"], prop_genre,
                alb["embedded_mb_albumid"], prop_mb_id, alb["embedded_discogs_url"], prop_dc_url,
                roon_m["remote_title"] if roon_m else None,
                roon_m["remote_artist"] if roon_m else None,
                roon_m["remote_track_count"] if roon_m else None,
                alb.get("roon_same_release_prob"),
                tag_chg_cnt, artwork_staged_count, classical_issue_cnt,
            ),
        )

    _enforce_classical_movement_totals(dst, src)
    if polish_classical_works:
        p_stats = _polish_classical_works_in_staging(
            dst, src, preserve_nicknames=preserve_nicknames
        )
        print(
            f"Classical work polish staged {p_stats['tags_staged']} tag ops across "
            f"{p_stats['files_touched']} files ({p_stats['albums_touched']} album dirs).",
            flush=True,
        )
    if short_titles:
        short_stats = stage_short_titles(dst, src)
        print(
            f"Short titles staged for {short_stats['tags_staged']} tracks. Kept {short_stats['kept_for_detail']} "
            f"with details that WORK and PART lack, and {short_stats['kept_for_uniqueness']} that would not be unique.",
            flush=True,
        )
    dst.commit()
    dst.execute("ANALYZE;")
    dst.execute("PRAGMA wal_checkpoint(TRUNCATE);")
    dst.execute("PRAGMA journal_mode = DELETE;")
    dst.close()
    src.close()

    for suffix in ("-wal", "-shm"):
        p = Path(str(tmp_out) + suffix)
        if p.exists():
            p.unlink()
    os.replace(tmp_out, out_db_path)

    print(f"Built linked staging database {out_db_path} in {time.monotonic()-t0:.2f}s (source DB untouched).", flush=True)


def build_classical_polish_staging_database(
    orig_db_path: Path,
    out_db_path: Path,
    *,
    preserve_nicknames: bool = True,
    short_titles: bool = False,
) -> dict[str, int]:
    """Build a standalone linked `proposed_enrichment.db` containing ONLY Wave 1 & 2 classical work polish ops."""
    t0 = time.monotonic()
    orig_db_path = orig_db_path.expanduser().resolve()
    out_db_path = out_db_path.expanduser().resolve()
    if orig_db_path == out_db_path:
        raise SystemExit("Error: output staging DB must be a separate file from source catalog DB!")

    orig_sha = sha256_file(orig_db_path)
    src = sqlite3.connect(f"file:{orig_db_path}?mode=ro", uri=True, timeout=30)
    src.row_factory = sqlite3.Row
    if not _has_table(src, "albums"):
        src.close()
        raise SystemExit(
            f"Error: {orig_db_path} has no `albums` table. Run reconcile_catalogs.py "
            "(--sources none) before build_proposed_enrichment.py."
        )

    tmp_out = out_db_path.with_name(out_db_path.name + ".tmp")
    for p in (tmp_out, Path(str(tmp_out) + "-wal"), Path(str(tmp_out) + "-shm")):
        if p.exists():
            p.unlink()

    dst = sqlite3.connect(str(tmp_out))
    dst.executescript(STAGING_SCHEMA_SQL)
    scan_run = src.execute("SELECT id, root_dir FROM scan_runs ORDER BY id DESC LIMIT 1").fetchone()
    dst.executemany(
        "INSERT INTO tag_format_mapping (canonical_key, vorbis_key, id3v24_utf8_frame, mp4_atom) VALUES (?, ?, ?, ?)",
        [(k, v[0], v[1], v[2]) for k, v in sorted(TAG_FORMAT_MAPPINGS.items())],
    )
    dst.execute(
        """
        INSERT INTO source_db_metadata
            (id, source_db_path, source_db_sha256, music_root_dir, source_scan_run_id, generated_at, policy_rules_json)
        VALUES (1, ?, ?, ?, ?, ?, ?)
        """,
        (
            str(orig_db_path),
            orig_sha,
            scan_run["root_dir"] if scan_run else "",
            scan_run["id"] if scan_run else None,
            dt.datetime.now(dt.timezone.utc).isoformat(),
            json.dumps(
                {
                    "mode": "classical_polish_only",
                    "preserve_nicknames": preserve_nicknames,
                    "read_only_music_folder": True,
                    "human_review_required_before_write": True,
                },
                ensure_ascii=False,
            ),
        ),
    )

    files_by_dir: dict[str, list[sqlite3.Row]] = defaultdict(list)
    for fr in src.execute("SELECT dir_path, audio_format, codec FROM files WHERE is_audio = 1"):
        files_by_dir[fr["dir_path"]].append(fr)

    for alb in src.execute("SELECT * FROM albums WHERE is_podcast = 0 ORDER BY id"):
        flist = files_by_dir.get(alb["dir_path"]) or []
        if not flist:
            continue
        phases = {classify_file_rollout(f["audio_format"], f["codec"])[0] for f in flist}
        r_phase = next(iter(phases)) if len(phases) == 1 else "phase2_mixed"
        dst.execute(
            """
            INSERT INTO proposed_albums (
                source_album_id, dir_path, track_count, formats, rollout_phase, tag_origin,
                primary_genre_category, enrichment_gate, review_priority, review_status, issues_json,
                local_album, proposed_album, local_albumartist, proposed_albumartist,
                local_composer, proposed_composer, local_date, proposed_date,
                local_label, proposed_label, local_catno, proposed_catno,
                local_barcode, proposed_barcode, local_genre, proposed_genre,
                proposed_tag_change_count, proposed_artwork_count, classical_work_issue_count
            ) VALUES (
                ?, ?, ?, ?, ?, ?,
                'classical', 'needs_review', 'P2_medium', 'pending_review', '["classical_work_polish"]',
                ?, ?, ?, ?,
                ?, ?, ?, ?,
                ?, ?, ?, ?,
                ?, ?, ?, ?,
                0, 0, 0
            )
            """,
            (
                alb["id"],
                alb["dir_path"],
                alb["track_count"],
                alb["formats"],
                r_phase,
                alb["tag_origin"],
                alb["local_album"],
                alb["local_album"],
                alb["local_albumartist"],
                alb["local_albumartist"],
                alb["local_composer"],
                alb["local_composer"],
                alb["local_date"],
                alb["local_date"],
                alb["local_label"],
                alb["local_label"],
                alb["local_catno"],
                alb["local_catno"],
                alb["local_barcode"],
                alb["local_barcode"],
                alb["local_genre"],
                alb["local_genre"],
            ),
        )

    p_stats = _polish_classical_works_in_staging(dst, src, preserve_nicknames=preserve_nicknames)
    if short_titles:
        short_stats = stage_short_titles(dst, src)
        print(
            f"Short titles staged for {short_stats['tags_staged']} tracks. Kept {short_stats['kept_for_detail']} "
            f"with details that WORK and PART lack, and {short_stats['kept_for_uniqueness']} that would not be unique.",
            flush=True,
        )
    # Prune albums with 0 staged changes so review_ui.py focuses strictly on touched classical albums
    dst.execute("DELETE FROM proposed_albums WHERE proposed_tag_change_count = 0")
    dst.commit()
    dst.execute("ANALYZE;")
    dst.execute("PRAGMA wal_checkpoint(TRUNCATE);")
    dst.execute("PRAGMA journal_mode = DELETE;")
    dst.close()
    src.close()

    for suffix in ("-wal", "-shm"):
        p = Path(str(tmp_out) + suffix)
        if p.exists():
            p.unlink()
    os.replace(tmp_out, out_db_path)

    print(
        f"Built classical-polish staging database {out_db_path} in {time.monotonic()-t0:.2f}s: "
        f"{p_stats['tags_staged']} tag ops across {p_stats['files_touched']} files "
        f"({p_stats['albums_touched']} album dirs).",
        flush=True,
    )
    return p_stats


def main() -> None:
    parser = argparse.ArgumentParser(description="Build linked proposed_enrichment.db for human review.")
    base = Path(__file__).resolve().parent
    parser.add_argument("--source-db", type=Path, default=base / "music_catalog.db")
    parser.add_argument("--cache-db", type=Path, default=base / "reconcile_cache.db")
    parser.add_argument("--out-db", type=Path, default=base / "proposed_enrichment.db")
    parser.add_argument(
        "--polish-classical-works",
        action="store_true",
        help="Run Wave 1 & 2 per-work classical tag normalizer (unify splits, clean PART/WORK noise, preserve nicknames, normalize non-colon TITLEs to WORK: PART).",
    )
    parser.add_argument(
        "--classical-polish-only",
        action="store_true",
        help="Build a focused staging DB containing ONLY Wave 1 & 2 per-work classical polish operations (no unrelated catalog stages).",
    )
    parser.add_argument(
        "--no-preserve-nicknames",
        action="store_true",
        help="With --polish-classical-works or --classical-polish-only, do not copy quoted nicknames from TITLE onto WORK/PART.",
    )
    parser.add_argument(
        "--short-titles",
        action="store_true",
        help="Propose short classical TITLEs for small displays, such as 'Beethoven: Violin Concerto op.61 - II'. WORK and PART keep the full names.",
    )
    args = parser.parse_args()
    if args.classical_polish_only:
        build_classical_polish_staging_database(
            args.source_db,
            args.out_db,
            preserve_nicknames=not args.no_preserve_nicknames,
            short_titles=args.short_titles,
        )
    else:
        build_staging_database(
            args.source_db,
            args.cache_db,
            args.out_db,
            polish_classical_works=args.polish_classical_works,
            preserve_nicknames=not args.no_preserve_nicknames,
            short_titles=args.short_titles,
        )


if __name__ == "__main__":
    main()
