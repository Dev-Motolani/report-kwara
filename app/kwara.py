"""Kwara State geography: the 16 LGAs and known landmarks with approximate coordinates."""

LGAS = {
    "Asa": (8.40, 4.40),
    "Baruten": (9.35, 3.30),
    "Edu": (8.95, 5.20),
    "Ekiti": (8.10, 5.20),
    "Ifelodun": (8.50, 4.90),
    "Ilorin East": (8.50, 4.65),
    "Ilorin South": (8.43, 4.58),
    "Ilorin West": (8.49, 4.54),
    "Irepodun": (8.15, 4.95),
    "Isin": (8.25, 5.05),
    "Kaiama": (9.60, 3.95),
    "Moro": (8.85, 4.55),
    "Offa": (8.15, 4.72),
    "Oke Ero": (8.15, 5.35),
    "Oyun": (8.10, 4.60),
    "Patigi": (8.73, 5.75),
}

# landmark keyword -> (display name, LGA, lat, lng)
LANDMARKS = {
    "post office": ("Post Office, Ilorin", "Ilorin West", 8.4966, 4.5426),
    "tanke": ("Tanke", "Ilorin South", 8.4799, 4.6125),
    "oja oba": ("Oja Oba Market", "Ilorin West", 8.4950, 4.5490),
    "unilorin": ("University of Ilorin", "Ilorin South", 8.4790, 4.6740),
    "bode saadu": ("Bode Saadu Junction", "Moro", 8.9390, 4.7820),
    "jebba": ("Jebba", "Moro", 9.1340, 4.8240),
    "share": ("Share", "Ifelodun", 8.8370, 5.0680),
    "tsaragi": ("Tsaragi", "Edu", 8.8890, 5.1130),
    "lafiagi": ("Lafiagi", "Edu", 8.8530, 5.4160),
    "kosubosu": ("Kosubosu", "Baruten", 9.5540, 3.2420),
    "omu-aran": ("Omu-Aran", "Irepodun", 8.1390, 5.1020),
    "omu aran": ("Omu-Aran", "Irepodun", 8.1390, 5.1020),
    "erin-ile": ("Erin-Ile", "Oyun", 8.0960, 4.6690),
    "erin ile": ("Erin-Ile", "Oyun", 8.0960, 4.6690),
    "offa": ("Offa", "Offa", 8.1490, 4.7200),
    "patigi": ("Patigi", "Patigi", 8.7280, 5.7550),
    "kaiama": ("Kaiama", "Kaiama", 9.6060, 3.9420),
    "okuta": ("Okuta", "Baruten", 9.2170, 3.1800),
    "afon": ("Afon", "Asa", 8.3580, 4.3870),
    "oke-oyi": ("Oke-Oyi", "Ilorin East", 8.5880, 4.7130),
    "oke oyi": ("Oke-Oyi", "Ilorin East", 8.5880, 4.7130),
    "pakata": ("Pakata", "Ilorin West", 8.5000, 4.5560),
    "challenge": ("Challenge", "Ilorin West", 8.4710, 4.5600),
    "geri alimi": ("Geri Alimi", "Ilorin South", 8.4730, 4.5740),
    "isanlu isin": ("Owu-Isin", "Isin", 8.2560, 5.0650),
    "osi": ("Osi", "Ekiti", 8.1030, 5.2270),
    "obbo": ("Obbo-Aiyegunle", "Ekiti", 8.0930, 5.1660),
    "ilemona": ("Ilemona", "Oyun", 8.1530, 4.6340),
    "ajase": ("Ajase-Ipo", "Irepodun", 8.2280, 4.8240),
}


def locate(lga: str | None, landmark: str | None, text: str = "") -> tuple[float, float, str]:
    """Best-effort coordinates. Returns (lat, lng, lga)."""
    hay = f"{landmark or ''} {text}".lower()
    for key, (_, l, lat, lng) in LANDMARKS.items():
        if key in hay:
            return lat, lng, l
    if lga and lga in LGAS:
        lat, lng = LGAS[lga]
        return lat, lng, lga
    return 8.4966, 4.5426, lga or "Unknown"  # default: Ilorin
