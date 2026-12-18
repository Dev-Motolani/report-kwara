"""Scripted demo callers for pitches and rehearsals.

Each scenario goes through the real pipeline (Gemini triage, routing, deduplication, escalation) exactly like a
call would; only the audio step is skipped, so the transcript stands in for what the caller said.
Places are ones app/kwara.py knows, so each lands on the map in the right spot.
Demo reports are stored with caller DEMO_CALLER so they can be cleared before a real pitch.
"""

DEMO_CALLER = "Demo caller"

# id, short label, language, channel, transcript (what the caller says)
SCENARIOS = [
    ("market_fire_yo", "Fire at Oja Oba market", "Yoruba", "voice",
     "Ẹ jọ̀wọ́, iná ti ń jó ní ọjà Oja Oba ní Ilorin! Ṣọ́ọ̀bù púpọ̀ ti ń jó, àwọn èèyàn kan há sínú rẹ̀, "
     "ẹ rán àwọn panápaná àti ọkọ̀ aláìsàn kíákíá."),
    ("market_fire_pidgin", "Second caller, same fire", "Pidgin", "voice",
     "Abeg una come quick, fire dey burn for Oja Oba market for Ilorin, the smoke plenty well well, "
     "people dey run comot, some people still dey inside."),
    ("crash_jebba_ha", "Tanker crash near Jebba", "Hausa", "voice",
     "Hatsari ya faru a hanyar Jebba, wata tanka ta kife ta toshe hanya, akwai mutane uku da suka ji rauni "
     "sosai, muna bukatar motar asibiti da jami'an hanya yanzu."),
    ("robbery_tanke_pidgin", "Armed robbery at Tanke", "Pidgin", "voice",
     "Armed robbers dey operate for Tanke junction now now, dem get gun, dem dey collect people phone and money, "
     "make police come sharp sharp."),
    ("kidnap_kaiama_ha", "Armed men near Kaiama farms", "Hausa", "voice",
     "Mun ga wasu mutane da bindigogi a cikin daji kusa da gonakinmu a Kaiama, sun tafi da manoma biyu, "
     "don Allah a turo jami'an tsaro."),
    ("flood_offa_en", "Flood in Offa", "English", "sms",
     "Heavy flood in Offa since last night, water has entered many houses near the river, families are on "
     "rooftops and we need help to evacuate children and old people."),
    ("transformer_ig", "Transformer explosion at Challenge", "Igbo", "voice",
     "Transformer gbawara na Challenge, Ilorin, waya ọkụ dabara n'okporo ụzọ, ọkụ na-enwu, "
     "biko zipu ndị ọrụ ọkụ na ndị mgbanyụ ọkụ ngwa ngwa."),
    ("labour_okeoyi_yo", "Woman in labour, PHC closed", "Yoruba", "voice",
     "Obìnrin aboyún kan ń rọbí ní Oke-Oyi, ilé ìwòsàn alábọ́dé tó wà níbí ti tì, kò sí nọ́ọ̀sì kankan, "
     "ẹ jọ̀wọ́ ẹ rán ọkọ̀ aláìsàn."),
    ("borehole_omuaran_yo", "Broken borehole in Omu-Aran", "Yoruba", "sms",
     "Kànga ẹ̀rọ (borehole) tó wà ní Omu-Aran ti bàjẹ́ fún ọ̀sẹ̀ méjì, kò sí omi mímu rárá fún gbogbo àdúgbò."),
    ("bridge_patigi_en", "Bridge collapsed on Patigi road", "English", "whatsapp",
     "The bridge on the road into Patigi has collapsed after the rain, cars cannot pass and a motorcycle "
     "almost fell in, please send someone to block the road."),
    ("prank_en", "Prank call", "English", "voice",
     "Hello hello, is this the place where you order pizza? Ha ha, I just want to greet you people."),
]

SCENARIO_BY_ID = {s[0]: s for s in SCENARIOS}


def as_dicts() -> list[dict]:
    return [{"id": i, "label": label, "language": lang, "channel": ch, "transcript": text}
            for i, label, lang, ch, text in SCENARIOS]
