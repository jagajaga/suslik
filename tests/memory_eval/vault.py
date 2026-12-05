# SPDX-License-Identifier: AGPL-3.0-only
"""An invented person's records for the public memory eval: Telegram and WhatsApp chats, email, a diary and notes, in
Polish, Portuguese and English. Every name, place, date and number here is made up: Valmeria and its towns (Ostrel,
Ardelle, the river Olne, the Morvesa cliffs) do not exist."""

TG_ZELMA = """---
aliases: ["Zelma Wrona"]
---
# Zelma Wrona

**2016-09-14 18:02 · Zelma Wrona**
No i co, zdecydowałeś się na przeprowadzkę?

**2016-09-14 18:05 · Me**
Tak, w styczniu przeprowadzamy się do Ostrelu. Znalazłem mieszkanie przy ulicy Młynarskiej, trzecie piętro.

**2016-09-14 18:07 · Zelma Wrona**
A praca?

**2016-09-14 18:10 · Me**
Odchodzę z „Północnego Mostu”, od lutego będę w Orbitale Systems jako lider backendu.

**2017-02-20 11:00 · Zelma Wrona**
Jak tam Ostrel? Jak Mruczek zniósł podróż?

**2017-02-20 11:04 · Me**
Mruczek darł się całą drogę, ale już się zadomowił. Miasto świetne, tylko kurs sternika zabiera wszystkie weekendy.

**2018-05-02 09:30 · Zelma Wrona**
Gratuluję patentu sternika!

**2018-05-02 09:31 · Me**
Dzięki! Dostałem dziesięcioletni, po dwóch latach kursów.
"""

TG_TATA = """---
aliases: ["Tata"]
---
# Tata

**2015-06-07 20:00 · Tata**
Działka gotowa, przyjedź w sobotę pomóc z dachem.

**2015-06-07 20:12 · Me**
Przyjadę w sobotę na dziesiątą, wezmę wkrętarkę.

**2017-11-30 19:00 · Tata**
Operację wyznaczyli na 12 grudnia, kardiologia w szpitalu wojewódzkim.

**2017-11-30 19:05 · Me**
Przylecę 10-go, lot z przesiadką w Wiedniu.

**2019-03-15 08:00 · Tata**
Sprzedałem starego Poloneza za 9 tysięcy.
"""

WA_LUCAS = """---
aliases: ["Lucas Ferreira"]
---
# Lucas Ferreira

**2017-04-09 21:15 · Lucas Ferreira**
Vens no sábado escalar nas falésias de Morvesa?

**2017-04-09 21:20 · Me**
Sim, apanho o comboio das 7h42 na estação de Ostrel-Centro.

**2018-10-01 10:00 · Lucas Ferreira**
Assinámos o contrato do apartamento em Ardelle, a mudança é a 15 de novembro!

**2019-06-18 17:45 · Lucas Ferreira**
A Léa está grávida, o bebé nasce em janeiro.
"""

WA_MARTA = """---
aliases: ["Marta Kowalska"]
---
# Marta Kowalska

**2018-01-12 13:00 · Marta Kowalska**
Are we still on for the Golvik trip in March?

**2018-01-12 13:04 · Me**
Yes, flights booked: 17 to 24 March, we stay at Loftet ved Kaia.

**2020-02-03 09:12 · Marta Kowalska**
I left Klarwerk, starting at Fjordline in Tampere next month.
"""

MAIL_TAX = """---
email: "servico@financas.example"
aliases: ["Repartição de Finanças de Ostrel"]
account: "personal"
---
# Repartição de Finanças de Ostrel

**2018-04-18 09:00 · Repartição de Finanças de Ostrel**
Subject: A sua declaração de rendimentos de 2017
A sua nota de liquidação está disponível. O seu processo está na Repartição de Finanças de Ostrel desde 1 de janeiro de 2017.
Montante a pagar: 2 340 euros, prazo de pagamento 15 de setembro de 2018.
"""

MAIL_BANK = """---
email: "noreply@bank.example"
aliases: ["Banco do Olne"]
account: "personal"
---
# Banco do Olne

**2017-03-01 10:00 · Banco do Olne**
Subject: Your new account
Your current account at Banco do Olne is open. Advisor: Ms Clara Dias, branch Ostrel Old Town.
"""

MAIL_RECRUIT = """---
email: "talent@orbitale.example"
aliases: ["Orbitale Systems Talent"]
account: "personal"
---
# Orbitale Systems Talent

**2016-08-30 16:00 · Orbitale Systems Talent**
Subject: Offer letter
We are happy to offer you the position of Backend Lead, start date 1 February 2017, annual salary 78,000 EUR,
office in Ostrel Cais Novo.
"""

DIARY = {
    "2016-12-31": "Podsumowanie roku: postanowiłem przeprowadzić się do Valmerii, odszedłem z pracy, sprzedałem samochód. Strasznie, ale słusznie.",
    "2017-01-16": "Pierwszy dzień w Ostrelu. Zimno, mieszkanie puste, spaliśmy na dmuchanym materacu. Mruczek pod łóżkiem.",
    "2017-09-08": "Oglądaliśmy fajerwerki nad Olne z Lucasem i Léą. Pierwszy raz poczułem się tu jak w domu.",
    "2018-09-02": "Zacząłem uczyć się włoskiego, po 20 minut dziennie w aplikacji. Cel: B1 do lata.",
    "2019-01-08": "Rzuciłem palenie. Trzecie podejście, tym razem z plastrami.",
    "2020-05-20": "Zapisałem się na listę oczekujących na ogródek działkowy. Czekać około 18 miesięcy.",
}

NOTES = {
    "General/Bike.md": "# Bike\nBought a Trek FX 3 for 890 euros at Bicicletas do Cais in June 2017. Frame size M.",
    "General/Doctors.md": "# Doctors\nMédica de família: Dra. Helena Marques, consultório na Rua dos Curtidores, Ostrel.\n"
                          "Dentist: Dr Paulo Girão, check-up every October.",
}


def write(root):
    """Write the vault under `root` (a pathlib.Path)."""
    files = {
        "Telegram/Zelma Wrona/2016.md": TG_ZELMA,
        "Telegram/Tata/2015.md": TG_TATA,
        "WhatsApp/Lucas Ferreira/2017.md": WA_LUCAS,
        "WhatsApp/Marta Kowalska/2018.md": WA_MARTA,
        "Gmail/personal/Repartição de Finanças/2018.md": MAIL_TAX,
        "Gmail/personal/Banco do Olne/2017.md": MAIL_BANK,
        "Gmail/personal/Orbitale Systems Talent/2016.md": MAIL_RECRUIT,
        **{f"Diary/{d}.md": f"---\ndate: {d}\n---\n{t}\n" for d, t in DIARY.items()},
        **NOTES,
        "Telegram/Assistant/2020.md": "**2020-01-01 10:00 · Assistant**\nYou moved to Ostrel in 2014.\n",  # the bot's own chat
    }
    for rel, text in files.items():
        p = root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text, encoding="utf-8")
    return root
