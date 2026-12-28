# AdaptiveCharge 5.5 — laadplanning en goedkoop laden

Deze beta bundelt planning rond een gedeelde laadpaal met afzonderlijke
voertuigprofielen met twee manieren om bereik te berekenen. Kies bij de laadpaal
**Eigen verbruik** voor Green of **AI-optimalisatie** voor Slim tussen de
geplande laadblokken. Zie [Enphase AI-optimalisatie](docs/CONTROL.md#520b8-enphase-ai-optimalisatie).
De integratie plant aanvullend laden naar een bereikdoel en vertrektijd.
De optionele economische regeling vergelijkt Green met later inkopen. Zonder
opdracht kan een afzonderlijke filter Green pauzeren wanneer netto terugleveren
meer oplevert dan het tijdgewogen gemiddelde van de complete bekende dagen.
Bij een vertrek buiten de bekende tarieven kiest vroege inkoop alleen kwartieren
onder dat gemiddelde minus een instelbare centaftrek. Noodzakelijk deadline-laden
houdt voorrang. Zie [economische planning](docs/ECONOMISCHE_PLANNING.md).

[**Goedkoop laden zonder opdracht**](docs/CONTROL.md#goedkoop-laden-zonder-opdracht)
kiest de goedkoopste losse kwartieren uit alle gepubliceerde tarieven vanaf nu.
Kies op de laadpaal **Automatisch goedkoop laden** en **Laadstrategie**.
Bij minstens 10%, 30% of 50% korting op de voorgaande 168 uur geldt per
nieuwe volledige tariefdag één maximum van respectievelijk 4/8/16 kwartieren
(Terughoudend), 8/12/16 (Gebalanceerd) of 12/20/32 (Actief). De standaard is
Gebalanceerd. Bij de overstap van 5.4 blijven de bestaande aantallen behouden
tot je zelf wisselt. Negatieve all-inprijzen vallen buiten deze maxima.
De laadpaal vraagt maximaal 16 A per fase.
De sensor **Automatische laadplanning** toont de selectie ook in rust.
**Start opdracht** heeft altijd voorrang op dit prijsadvies. Een eerdere Stop,
de hoofdschakelaar, de laadpaalgrenzen en de autolimiet blijven gelden.
Met **Automatisch laden hervatten** op het laadpaalapparaat hef je een handmatige
prijspauze op zonder een laadopdracht te geven. Alleen een geselecteerd kwartier
kan dan tot laden leiden. De selectie houdt geen rekening met de vrije accuruimte.

**Limiet verhogen** staat per auto standaard uit. Een bestaand maximum van
85% telt ook als je dit vóór Start in de auto hebt ingesteld. Vraagt je doel
90%, dan plant AdaptiveCharge tot 85%. Zet **Limiet verhogen** aan en druk op
**Start** om één keer 90% aan te vragen. De planning volgt de terugmelding van
de auto. Een hogere limiet blijft staan. Ook onder 80% werkt dit zo.

De schakelaar verschijnt bij een instelbare autolimiet en gaat na Start
weer uit. Bij een gewijzigd doel kun je hem opnieuw aanzetten en Start geven.
Goedkoop laden zonder opdracht, een herstart en een aanpassing van het bereik
geven op zichzelf geen toestemming. Een reset in de auto blijft gelden.

**Stopcontrole** gebruikt het gemeten laadvermogen. Blijft de auto na een
stop via de paal laden, dan probeert AdaptiveCharge bij een eigen opdracht
eerst de Enphase-stopactie en zo nodig de laadschakelaar van de aangesloten
auto. Die laatste stap is beschikbaar bij **Actueel resterend bereik** met
een gekoppelde laadschakelaar van de auto. Home Assistant meldt iedere
stoppoging via de auto.

Zonder bruikbare prijzen plant hij één aaneengesloten blok om het doel vóór vertrek te halen.
Drie uur laden voor 06:15 begint dan om 03:15, zonder extra prijsplanreserve.
Is het doel op de vertrektijd nog open, dan gaat dezelfde opdracht direct verder
zolang de auto nog is aangesloten en de laadgrenzen het toelaten.
Terugkerende prijzen herplannen dezelfde opdracht; de energieboekhouding blijft staan.

Elke auto heeft een **Laadplanning**-sensor: de staat is de resterende geplande
laadduur in minuten; `quarters` bevat per kwartier de geplande minuten en kWh,
inclusief nulkwartieren tussen blokken. Zie [het kaartvoorbeeld](examples/planning-card.yaml).
Vervang daarin de voorbeeldentiteit door de werkelijke planningssensor van je auto.
De kWh zijn de totale geplande AC-laadenergie tijdens Manual, inclusief eventuele
zon in die vensters. De economische planner toont daarnaast apart toegewezen
Green-energie en pauzes. Deze toewijzing is geen voorspelling van alle autonome
Green-opbrengst: Enphase kan meer overschot benutten dan het nog benodigde budget.

**De hoofdschakelaar staat standaard uit.** Uit betekent alleen meerekenen.
Met de hoofdschakelaar aan en een expliciete Start bestuurt de integratie de
geselecteerde auto via de bestaande Enphase-/voertuigintegraties. De oude
controller moet uit staan; actieve native opdrachten worden niet overgenomen.
Fasen en ampères blijven bij Enphase. Zie [bediening en testgrenzen](docs/CONTROL.md).

AdaptiveCharge gebruikt de actuele kabelstatus voor een geplande laadpauze.
De Enphase-entiteit `Last Session` wordt bij een update als invoer verwijderd.
Een bestaande eigen koppeling voor een actuele aansluitidentiteit blijft beschikbaar.
Een nieuwe Start voor een andere auto vervangt de vorige opdracht zodra de
autowissel en de overdracht veilig zijn. Stop, bevestigd loskoppelen en vertrek
volgens de ingestelde voertuigsensor sluiten de opdracht af. Bij Enphase
AI-optimalisatie zet AdaptiveCharge een door zichzelf ingestelde Handmatig-modus
terug naar Slim zodra de laadpaal bevestigd vrij is. Stop houdt het laden op
dezelfde aansluiting uit. De maximale Manual-laadtijd geldt per opdracht.

## Installeren via HA Marketplace

Voeg `Patrick1610/AdaptiveCharge` zo nodig toe als custom repository van het type
**Integration**. Zet bij die repository **Show beta versions** aan, open opnieuw
downloaden en kies de gewenste gepubliceerde beta. Controleer het versienummer
voordat je de update installeert.
Home Assistant 2026.11.1 of nieuwer is vereist. Voeg vervolgens
**AdaptiveCharge** toe onder Apparaten & diensten, met één hoofdinstantie
voor de laadpaal en afzonderlijke voertuigen als subconfiguraties.

Zonneplan gebruikt de bestaande all-in prijs voor afname. Koppel voor de
terugleververgelijking vanaf 1 januari 2027 onder **Tariefinstellingen** de
Enever-sensor **Stroomprijs Beursprijs**, met kale kwartierprijzen in EUR/kWh.
Grovere afnameprijzen blijven bruikbaar voor laden op netstroom.

Van 2027 tot en met 2029 gebruikt AdaptiveCharge de [kwartierbodem uit artikel 7.3][zp-2027]
van 50% van het kale afnametarief, inclusief inkoopvergoeding en exclusief
energiebelasting en btw. AdaptiveCharge toetst de kwartierbodem op de
terugleververgoeding vóór btw. Voor de laadplanning vermenigvuldigt het de
uitkomst eenmaal met de bestaande btw-factor en vergelijkt die met de all-in
afnameprijs. Met de [Zonnebonus][zp-bonus] tellen de
inkoopvergoeding en 10% beide mee binnen 7.500 kWh per kalenderjaar en de zonuren
in De Bilt. De 10% geldt bij een positieve som van beursprijs en inkoopvergoeding.
Schakel de bonus alleen in met een geschikte terugleverbron en jaarteller.
De planning telt alleen de bonusruimte mee die, gegeven die teller en het
ingestelde maximale terugleververmogen, zeker beschikbaar is. Bij gemengde
PV- en batterijexport is de feitelijke herkomst bepalend voor de bonus.

Negatieve kwartierbedragen behouden hun teken. Als de bodem of bonus een
negatieve beursprijs tot nul of hoger zou brengen, markeert AdaptiveCharge
dat kwartier als onzeker omdat Zonneplan ook negatieve kwartiervergoeding
voorschrijft. Bekende kwartieren en afnameplanning blijven bruikbaar.
Een geplande economische pauze vraagt ook een bekende prijs voor de
geselecteerde zonnestroom waarmee de planner die pauze vergelijkt.
Geplande kosten vergelijken kwartierprijzen vóór maandafrekening.

De read-only actie `adaptive_charge_preview.estimate_zonneplan_month` schat
de maandcorrectie met complete, gemeten gegevens. Geef `month` in `YYYY-MM`
en `quarters` als lijst met `start` (ISO-tijd met tijdzone), `export_kwh`
en de positieve of negatieve prijs `rate_eur_kwh` vóór maandcorrectie op dezelfde
geldgrondslag. Geef ook nul-exportkwartieren op, waar de prijs mag ontbreken.
De actie geeft het bedrag vóór correctie, de correctie naar minimaal nul en het
volumegewogen gemiddelde. Gebruik voor onduidelijke kwartieren een door de
leverancier bevestigd tarief. AdaptiveCharge leest geen facturen in.

[zp-2027]: https://zonneplan-site.s3.amazonaws.com/uploads/2026/11/product-voorwaarden-dynamisch.pdf#page=4
[zp-bonus]: https://www.zonneplan.nl/energie/zonnebonus


Deze beta behoudt het domein `adaptive_charge_preview` voor een gewone update van
5.0.0b1. Bestaande entries, voertuigsubentries en entiteitsidentiteiten blijven staan.
Een oude AdaptiveCharge v4-entry
wordt niet automatisch gemigreerd of gebruikt. Deze release verwijdert geen reeds
geïnstalleerde v4-code of entries. HA Marketplace ruimt de oude domeinmap bij deze naamswijziging
niet betrouwbaar op. Controleer daarom vóór een eventuele herstart:

1. Noteer of archiveer de oude configuratie en verwijder **alleen** de oude
   `adaptive_charge`-integratie-entries. Alleen deactiveren is voor deze upgrade
   niet voldoende: HA Marketplace weigert een domeinwijziging zolang een oude entry bestaat.
   Verwijder vervolgens de oude HA Marketplace-installatie en installeer de geselecteerde
   v5-beta opnieuw. Laat de werkende native scripts, automations en helpers staan.
2. Controleer of `/config/custom_components/adaptive_charge` is achtergebleven.
   Verplaats die oude map buiten `custom_components` naar een eigen archief of
   verwijder haar pas na archivering. Het gedeactiveerd houden van oude entries
   blijft nodig; bestanden verplaatsen is geen entrymigratie.
3. Controleer na HA Marketplace-download alle integratiebestandhashes met het bij de release
   gevoegde JSON-bewijs, zoals uitgelegd in [PREVIEW.md](docs/PREVIEW.md#installeren-naast-de-bestaande-regeling).

HA Marketplace kan na vervanging om een HA-herstart vragen. AdaptiveCharge
bewaart de opdracht en het energiebudget. Bij twijfel over de aansluiting wacht
het op actuele bevestiging van dezelfde auto. Je kunt de actuele aansluiting ook
zelf bevestigen door Start te drukken op dezelfde auto.

Zie [de volledige besturing](docs/CONTROL.md) en de
[historische 5.0-previewberekeningen](docs/PREVIEW.md). Softwaretests zijn geen fysiek functioneel akkoord
voor doelstop of natuurlijk bijladen bij beide auto's.

### Bereikberekening kiezen

Kies op basis van de betekenis van je sensoren, ongeacht het automerk:

| Berekening | Bereikbron | Werking |
| --- | --- | --- |
| Actueel resterend bereik | De resterende kilometers bij de huidige acculading | Rekent het gewenste bereik om met de huidige verhouding tussen range en SOC; SOH wordt niet nogmaals toegepast. |
| Volbereik met SOH-correctie | Een referentie bij 100% accu, vóór SOH-correctie | Corrigeert het volbereik voor SOH en leidt daaruit het benodigde percentage af. Zonder SOH-bron is de correctie 100%. |

Een helper die zelf resterend bereik berekent hoort bij de eerste keuze.
Het [ID.3-helpervoorbeeld](examples/id3-remaining-range.yaml) gebruikt de gemelde
resterende kilometers, behalve bij ontbrekende waarden of de bekende 312-sentinel.
Dan rekent het `312 × SOH/100 × SOC/100`; ontbrekende SOH valt terug op de laatst
geldige waarde of 90%. De bijbehorende SOH-referentie is een tweede native
templatehelper die zijn laatst bekende waarde herstelt. Dit YAML-bestand bevat
formulierwaarden voor helpers en wordt niet rechtstreeks als HA-package geladen.
Een berekende waarde krijgt geen verzonnen voertuigmeettijd.

De keuze verandert geen bestaande voertuigconfiguratie automatisch. Laden starten
via de auto blijft optioneel bij actueel resterend bereik. De laadpaalbediening
blijft Enphase. Toestemmingen uit oudere versies vervallen.

## Ontwikkelen

```sh
python3.14 -m venv .venv
.venv/bin/python -m pip install -r requirements-preview-test.txt
.venv/bin/python -m pytest tests -q
```

`custom_components/` bevat uitsluitend de nieuwe integratie, conform de
HA Marketplace-repository-indeling. De ongewijzigde v4-bron staat als archief onder
`legacy/v4/`, met de oude uitleg in [LEGACY_V4.md](docs/LEGACY_V4.md).
Die archiefcode wordt niet door HA Marketplace geïnstalleerd. Historische tests blijven
meedraaien naast tests die de huidige integratie en HA-platformsetup uitvoeren.
