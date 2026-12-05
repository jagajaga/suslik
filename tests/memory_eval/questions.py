# SPDX-License-Identifier: AGPL-3.0-only
"""50 questions about the invented person in vault.py. Each has:
- `terms`: what the bot is told to pass (the same queries in each language of the invented records);
- `answer`: text that must appear in the passages ask returns, matched case-insensitively.
The question's language often differs from the record's."""

Q = [
    # moving and paperwork
    ("When did I move to Ostrel?", ["przeprowadzka Ostrel", "pierwszy dzień Ostrel", "moved Ostrel", "mudança Ostrel"], "Pierwszy dzień w Ostrelu"),
    ("Where was my first flat in Ostrel?", ["mieszkanie Ostrel", "ulica Młynarska", "apartment Ostrel", "apartamento Ostrel"], "Młynarskiej"),
    ("Since when is my tax file with the Ostrel tax office?", ["Repartição de Finanças", "urząd skarbowy Ostrel", "tax office Ostrel"], "desde 1 de janeiro de 2017"),
    ("How much tax did I owe for 2017?", ["nota de liquidação", "montante a pagar", "podatek 2017", "tax 2017"], "2 340 euros"),
    ("When is the 2017 tax payment due?", ["prazo de pagamento", "termin zapłaty podatku", "tax due date"], "15 de setembro de 2018"),
    ("When did I get my skipper's licence?", ["patent sternika", "sternik", "skipper licence", "carta de patrão"], "2018-05-02"),
    ("How long is my skipper's licence valid?", ["patent sternika", "dziesięcioletni", "skipper licence valid"], "dziesięcioletni"),
    ("When did I join the allotment waiting list?", ["ogródek działkowy lista", "allotment waiting list", "horta comunitária"], "Zapisałem się na listę"),
    ("How long is the allotment wait?", ["ogródek działkowy czekać", "allotment wait"], "18 miesięcy"),
    ("When did I decide to move to Valmeria?", ["przeprowadzić się do Valmerii", "decided move Valmeria", "podsumowanie roku"], "przeprowadzić się do Valmerii"),
    # work
    ("Which company did I leave in 2016?", ["odchodzę z pracy", "odszedłem z pracy", "left job 2016"], "Północnego Mostu"),
    ("Where do I work in Ostrel?", ["praca Ostrel", "Orbitale Systems", "job Ostrel", "trabalho Ostrel"], "Orbitale Systems"),
    ("What is my job title at Orbitale?", ["Orbitale position", "lider backendu", "Backend Lead"], "Backend Lead"),
    ("What salary did Orbitale offer?", ["offer letter salary", "pensja Orbitale", "salário"], "78,000 EUR"),
    ("When did I start at Orbitale?", ["start date Orbitale", "od lutego Orbitale", "offer letter"], "1 February 2017"),
    ("Where is the Orbitale office?", ["Orbitale office", "biuro Orbitale", "escritório Cais Novo"], "Cais Novo"),
    # family
    ("When was dad's heart surgery?", ["operacja tata", "operację wyznaczyli", "kardiologia", "surgery dad"], "12 grudnia"),
    ("Which hospital was dad's surgery in?", ["kardiologia szpital", "operacja szpital", "hospital surgery"], "szpitalu wojewódzkim"),
    ("How did I fly to dad for the surgery?", ["przylecę lot", "lot przesiadka", "flight dad"], "przesiadką w Wiedniu"),
    ("What did dad sell in 2019?", ["sprzedałem Poloneza", "tata sprzedał", "dad sold car"], "Poloneza"),
    ("For how much did dad sell the Polonez?", ["Poloneza tysięcy", "Polonez cena", "Polonez price"], "9 tysięcy"),
    ("When did I help dad with the allotment roof?", ["działka dach", "dachem sobota", "allotment roof"], "2015-06-07"),
    ("What tool did I bring for the roof?", ["działka dach wkrętarka", "wezmę wkrętarkę", "roof drill"], "wkrętarkę"),
    # cat
    ("What is my cat's name?", ["kot Mruczek", "Mruczek", "cat name"], "Mruczek"),
    ("How did the cat handle the move?", ["Mruczek podróż", "Mruczek przeprowadzka", "cat move"], "darł się całą drogę"),
    # friends
    ("Where did Lucas move in 2018?", ["Lucas apartamento", "mudança Ardelle", "Lucas przeprowadzka"], "Ardelle"),
    ("When did Lucas move in?", ["Lucas mudança", "Lucas apartamento novembro", "Lucas mieszkanie"], "15 de novembro"),
    ("When is Lucas and Léa's baby due?", ["Léa grávida", "bebé nasce", "Lucas dziecko", "baby due"], "janeiro"),
    ("Where did I go climbing with Lucas?", ["escalar Lucas", "wspinaczka", "climbing Morvesa"], "Morvesa"),
    ("Which train did I take to the climbing?", ["comboio escalar", "pociąg Morvesa", "train 7h42"], "7h42"),
    ("Where did Marta move for work?", ["Marta Fjordline", "Marta new job", "Marta praca"], "Tampere"),
    ("Which company did Marta leave?", ["Marta left", "Marta Klarwerk", "Marta odeszła"], "Klarwerk"),
    ("Where did we stay in Golvik?", ["Golvik hotel", "Golvik nocleg", "Loftet ved Kaia"], "Loftet ved Kaia"),
    ("What were the dates of the Golvik trip?", ["Golvik flights", "wyjazd Golvik", "viagem Golvik"], "17 to 24 March"),
    ("Who did I watch the river fireworks with?", ["fajerwerki Olne", "fireworks Olne", "fogo de artifício"], "Lucasem i Léą"),
    ("When did I first feel at home in Ostrel?", ["poczułem się jak w domu", "felt at home Ostrel"], "2017-09-08"),
    ("Who congratulated me on the skipper's licence in 2018?", ["gratuluję patentu sternika", "skipper licence congratulations"], "Zelma Wrona"),
    # money, bank
    ("Which bank is my account in Valmeria?", ["conta bancária", "konto bankowe Valmeria", "bank account"], "Banco do Olne"),
    ("Who is my bank advisor?", ["gestora de conta", "Advisor Banco do Olne", "doradca bankowy"], "Clara Dias"),
    ("When did I open my bank account in Valmeria?", ["new account", "account open", "otworzyłem konto"], "2017-03-01"),
    ("What did I do with my car before moving?", ["sprzedałem samochód", "sold car", "carro vendido"], "sprzedałem samochód"),
    # health and habits
    ("Who is my GP in Ostrel?", ["médica de família", "lekarz rodzinny", "GP doctor"], "Helena Marques"),
    ("Where is my GP's practice?", ["consultório médica", "lekarz adres", "GP address"], "Curtidores"),
    ("Who is my dentist?", ["dentist", "dentysta", "dentista"], "Paulo Girão"),
    ("When do I go for a dental check-up?", ["dentist check-up", "dentysta przegląd", "dentista consulta"], "October"),
    ("When did I quit smoking?", ["rzuciłem palenie", "quit smoking", "deixar de fumar"], "Rzuciłem palenie"),
    ("How did I quit smoking this time?", ["rzuciłem palenie plastry", "quit smoking patches"], "plastrami"),
    ("Which language did I start learning in 2018?", ["uczyć się włoskiego", "learning Italian", "aprender italiano"], "włoskiego"),
    # things
    ("Which bike did I buy?", ["bought bike", "rower kupiłem", "bicicleta comprada"], "Trek FX 3"),
    ("How much did my bike cost?", ["bike price", "rower cena", "preço bicicleta"], "890 euros"),
]
assert len(Q) == 50
