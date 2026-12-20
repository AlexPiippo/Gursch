#!/usr/bin/env python3
"""
Gursch - kortspel för 2-6 spelare (du mot datorspelare i terminalen).

Kör:
    python gursch.py                 # du + 3 datorspelare
    python gursch.py -n 5            # du + 4 datorspelare
    python gursch.py --bots -n 4     # bara datorspelare (för test/demo)
    python gursch.py --seed 42       # reproducerbar giv

Skriv "avsluta" vid valfri fråga för att avsluta.
"""
import argparse
import random
from collections import Counter
from dataclasses import dataclass

SUITS = "♥♠♦♣"
RANK_NAMES = {11: "KN", 12: "D", 13: "K", 14: "E"}
NAME_TO_RANK = {"kn": 11, "j": 11, "d": 12, "k": 13, "e": 14, "a": 14}
GROUP_NAMES = {1: "", 2: "par ", 3: "triss ", 4: "fyrtal ", 5: "femtal "}


# --------------------------------------------------------------------------
# Kort och hjälpfunktioner
# --------------------------------------------------------------------------
@dataclass(frozen=True)
class Card:
    rank: int  # 2..14 (11=KN, 12=D, 13=K, 14=E)
    suit: str

    def __str__(self):
        return f"{RANK_NAMES.get(self.rank, self.rank)}{self.suit}"

    @property
    def is_seven(self):
        return self.rank == 7

    @property
    def points(self):
        """Poäng för kort som blir kvar på handen (7an = 2)."""
        return 2 if self.rank == 7 else self.rank


def rank_name(r):
    return str(RANK_NAMES.get(r, r))


def fmt(cards):
    return " ".join(str(c) for c in cards)


def sort_key(c):
    return (c.rank, SUITS.index(c.suit))


def parse_rank(s):
    s = s.strip().lower()
    if s in NAME_TO_RANK:
        return NAME_TO_RANK[s]
    if s.isdigit() and 2 <= int(s) <= 14:
        return int(s)
    return None


def parse_indices(s, size):
    """'1 3' eller '1,3' -> [0, 2] (None om ogiltigt)."""
    parts = s.replace(",", " ").split()
    if not parts:
        return None
    try:
        idx = [int(p) - 1 for p in parts]
    except ValueError:
        return None
    if len(set(idx)) != len(idx) or any(i < 0 or i >= size for i in idx):
        return None
    return idx


def parse_call(s):
    """'game' -> 0, '1'..'5' -> int, annars None."""
    s = s.strip().lower()
    if s in ("game", "g", "0"):
        return 0
    if s.isdigit() and 1 <= int(s) <= 5:
        return int(s)
    return None


def ask(prompt):
    try:
        s = input(prompt).strip()
    except EOFError:
        raise SystemExit("\nSpelet avslutat.")
    if s.lower() == "avsluta":
        raise SystemExit("Spelet avslutat.")
    return s


def ask_yes_no(prompt):
    while True:
        s = ask(prompt).lower()
        if s in ("j", "ja", "y", "yes"):
            return True
        if s in ("n", "nej", "no"):
            return False
        print("Svara j eller n.")


# --------------------------------------------------------------------------
# Spelregler som rena funktioner
# --------------------------------------------------------------------------
def analyse(cards):
    """
    Kontrollerar om korten bildar en giltig mängd (alla av samma värde, 7or är jokrar).
    Returnerar (ok, värde). Värdet är None om mängden bara består av 7or.
    """
    real = {c.rank for c in cards if not c.is_seven}
    if len(real) > 1:
        return False, None
    return True, (next(iter(real)) if real else None)


def lowest_cards(hand, k):
    """De k lägsta korten (real kort före 7or vid lika poäng)."""
    return sorted(hand, key=lambda c: (c.points, c.is_seven, SUITS.index(c.suit)))[:k]


def forced_play(hand, k, top):
    """
    Kan man inte höja måste man lägga de kort man har som är högre än bordets värde
    (högst k st, de högsta först) och fylla upp med de lägsta av resten.
    7or räknas inte som "högre" (de kan aldrig höja) men är alltid låga fyllnadskort.
    """
    higher = sorted((c for c in hand if not c.is_seven and c.rank > top),
                    key=lambda c: (-c.rank, SUITS.index(c.suit)))
    forced = higher[:k]
    rest = [c for c in hand if c not in forced]
    return forced + lowest_cards(rest, k - len(forced))


def classify_play(hand, cards, top):
    """
    Bedömer ett svarsdrag.
    - 'capture': k kort av samma värde (7or joker) högre än `top`
      (en mängd bestående enbart av 7or kan aldrig höja)
    - 'forced': kan inte höja -> alla kort man har som är högre än `top` (högst k st)
      måste läggas, resten fylls upp med de lägsta korten
    - None: ogiltigt
    """
    k = len(cards)
    ok, val = analyse(cards)
    if ok and val is not None and val > top:
        return "capture", val
    if ok and any(c.is_seven for c in cards) and (val is None or val == top):
        return "match", top  # 7an matchar bordets värde och tar ledningen utan att höja
    higher = [c for c in hand if not c.is_seven and c.rank > top]
    m = min(k, len(higher))
    if sum(1 for c in cards if c in higher) != m:
        return None, None
    rest_hand = [c for c in hand if c not in higher]
    rest_cards = [c for c in cards if c not in higher]
    low = sorted(c.points for c in rest_hand)[:k - m]
    if sorted(c.points for c in rest_cards) == low:
        return "forced", top
    return None, None


def capture_options(hand, k, top):
    """Alla sätt att höja: lista med (antal_sjuor_använda, värde, kort), bästa först."""
    sevens = [c for c in hand if c.is_seven]
    by_rank = {}
    for c in hand:
        if not c.is_seven:
            by_rank.setdefault(c.rank, []).append(c)
    opts = []
    for v in range(top + 1, 15):
        real = by_rank.get(v, [])
        if not real or len(real) + len(sevens) < k:
            continue
        take_real = real[:k]
        need = k - len(take_real)
        opts.append((need, v, take_real + sevens[:need]))
    opts.sort(key=lambda o: (o[0] > 0, o[1], o[0]))
    return opts

def match_options(hand, k, top):
    """k kort med minst en 7a som matchar bordets värde (tar ledningen utan att höja)."""
    sevens = [c for c in hand if c.is_seven]
    real = [c for c in hand if not c.is_seven and c.rank == top][:k - 1]
    need = k - len(real)
    if not sevens or len(sevens) < need:
        return None
    return real + sevens[:need]


def bot_choose(hand, k, top):
    """Datorspelarens svar: höj om möjligt, annars matcha med 7a, annars tvingat drag."""
    opts = capture_options(hand, k, top)
    if opts:
        return opts[0][2]
    m = match_options(hand, k, top)
    if m:
        return m
    return forced_play(hand, k, top)

def keep_score(card, hand):
    """Hur värdefullt ett kort är att behålla (för datorspelarna)."""
    if card.is_seven:
        return 100
    cnt = sum(1 for c in hand if c.rank == card.rank)
    return (cnt - 1) * 40 + (14 - card.rank)


def weak_count(hand):
    """Antal höga ensamma kort (8+ utan par) - dem vill datorn bli av med."""
    cnt = Counter(c.rank for c in hand)
    return sum(1 for c in hand if not c.is_seven and cnt[c.rank] == 1 and c.rank >= 8)


# --------------------------------------------------------------------------
# Spelet
# --------------------------------------------------------------------------
class Game:
    def __init__(self, n_players, human=True, seed=None):
        self.n = n_players
        self.human = human
        self.rng = random.Random(seed)
        if human:
            self.names = ["Du"] + [f"Bot {i}" for i in range(1, n_players)]
        else:
            self.names = [f"Bot {i}" for i in range(1, n_players + 1)]
        self.totals = [0] * n_players
        self.dealer = self.rng.randrange(n_players)
        self.deck, self.discard, self.pending = [], [], []
        self.hands = {}

    # ---------- små hjälpare ----------
    def is_human(self, seat):
        return self.human and seat == 0

    def show_hand(self, seat):
        hand = self.hands[seat]
        hand.sort(key=sort_key)
        print("  Din hand: " + "  ".join(f"[{i + 1}] {c}" for i, c in enumerate(hand)))

    # ---------- kortlek ----------
    def new_deck(self):
        self.deck = [Card(r, s) for r in range(2, 15) for s in SUITS]
        self.rng.shuffle(self.deck)
        self.discard, self.pending = [], []

    def refill(self, n):
        """Blanda den slängda högen och lägg den under resterande kort."""
        pool, self.discard = self.discard, []
        if len(self.deck) + len(pool) < n:  # nödfall: ta även årets pågående slängar
            pool += self.pending
            self.pending = []
        self.rng.shuffle(pool)
        self.deck = pool + self.deck  # pop() tar från slutet = gamla resten först

    def deliver(self, seat, n):
        """Ger spelaren n nya kort enligt reglerna (uppvänt erbjudande vid 1 kort / slut på leken)."""
        shortage = len(self.deck) < n
        if shortage:
            self.refill(n)
            print(f"  (Leken tog slut – den slängda högen blandas. Alla {n} kort delas uppvända.)")
        if n == 1 or shortage:
            offered = [self.deck.pop() for _ in range(n)]
            print(f"  Uppvänt till {self.names[seat]}: {fmt(offered)}")
            if self.wants_offered(seat, offered):
                print(f"  {self.names[seat]} tar emot kortet." if n == 1 else f"  {self.names[seat]} tar emot korten.")
                return offered
            print(f"  {self.names[seat]} tackar nej och får nedvända kort.")
            self.discard += offered
            if len(self.deck) < n:
                self.refill(n)
        return [self.deck.pop() for _ in range(n)]

    def exchange(self, discards, order):
        """discards: {plats: [kort]} (korten är redan borttagna från handen)."""
        for cards in discards.values():
            self.pending += cards
        for seat in order:
            if seat not in discards:
                continue
            new = self.deliver(seat, len(discards[seat]))
            self.hands[seat] += new
            if self.is_human(seat):
                self.hands[seat].sort(key=sort_key)
                print(f"  Du fick: {fmt(new)}")
        self.discard += self.pending
        self.pending = []

    # ---------- beslut: datorspelare + människa ----------
    def wants_offered(self, seat, offered):
        if self.is_human(seat):
            q = "Vill du ha kortet? (j/n): " if len(offered) == 1 else "Vill du ha korten? (j/n): "
            return ask_yes_no(q)
        hand = self.hands[seat]
        ranks = {c.rank for c in hand}
        if len(offered) == 1:
            c = offered[0]
            return c.is_seven or c.rank in ranks or c.rank <= 6
        return any(c.is_seven for c in offered) or sum(c.points for c in offered) / len(offered) <= 8

    def choose_discard(self, seat, n):
        hand = self.hands[seat]
        if self.is_human(seat):
            while True:
                self.show_hand(seat)
                idx = parse_indices(ask(f"  Vilka {n} kort slänger du? (index, t.ex. 1 3): "), len(hand))
                if idx is None or len(idx) != n:
                    print(f"  Ange exakt {n} olika index.")
                    continue
                cards = [hand[i] for i in idx]
                for c in cards:
                    hand.remove(c)
                return cards
        ranked = sorted(hand, key=lambda c: keep_score(c, hand))
        cards = ranked[:n]
        for c in cards:
            hand.remove(c)
        return cards

    def call_or_game(self, seat, text):
        """Returnerar 0 (game) eller 1-5."""
        if self.is_human(seat):
            self.show_hand(seat)
            while True:
                v = parse_call(ask(text))
                if v is not None:
                    return v
                print("  Skriv 1-5 eller 'game'.")
        w = weak_count(self.hands[seat])
        return min(w, 5) if w >= 1 else 0

    # ---------- byten ----------
    def negotiate(self, participants, label):
        names = ", ".join(self.names[s] for s in participants)
        print(f"\n--- {label}: {names} ---")
        props = {}
        for s in participants:
            props[s] = self.call_or_game(
                s, "  Hur många kort vill du slänga (1-5) eller 'game'?: ")
            print(f"  {self.names[s]} säger: {'game' if props[s] == 0 else str(props[s]) + ' kort'}")
            if props[s] == 0:
                print("  Spelet startar!")
                return 0
        for _ in range(8):
            if len(set(props.values())) == 1:
                break
            print("  Förslag: " + ", ".join(f"{self.names[s]} {props[s]}" for s in participants))
            changed = False
            for s in participants:
                if self.is_human(s):
                    self.show_hand(s)
                    while True:
                        r = ask("  Ändra ditt förslag? (1-5, 'game', eller Enter för att behålla): ")
                        if r == "":
                            new = None
                            break
                        new = parse_call(r)
                        if new is not None:
                            break
                        print("  Skriv 1-5, 'game' eller tryck Enter.")
                else:
                    mn = min(props.values())
                    new = mn if props[s] > mn else None
                if new is not None and new != props[s]:
                    props[s] = new
                    changed = True
                    print(f"  {self.names[s]} ändrar till: {'game' if new == 0 else str(new) + ' kort'}")
                    if new == 0:
                        print("  Spelet startar!")
                        return 0
            if not changed:
                break
        n = min(props.values())
        print(f"  Överenskommet: {n} kort byts.")
        return n

    def run_exchanges(self, order, winner):
        """Byte 1-3. Returnerar när spelet ska börja."""
        hands = self.hands
        participants = set()

        # Specialfall: ingen klädd/ess -> får byta alla fem före utropet
        full = {}
        for s in order:
            if all(c.rank < 11 for c in hands[s]):
                if self.is_human(s):
                    self.show_hand(s)
                    take = ask_yes_no("  Du har inga klädda kort eller ess. Byta alla fem? (j/n): ")
                else:
                    take = True
                if take:
                    full[s] = list(hands[s])
                    hands[s].clear()
                    print(f"  {self.names[s]} byter alla fem kort (inga klädda kort/ess).")
        if full:
            self.exchange(full, order)
            participants |= set(full)

        # Byte 1
        print("\n--- Byte 1 ---")
        n = self.call_or_game(
            winner, f"  {self.names[winner]}: hur många kort slänger du (1-5) eller 'game'?: ")
        if n == 0:
            print(f"  {self.names[winner]} säger game!")
            return
        print(f"  {self.names[winner]} slänger {n} kort.")
        rot = order[order.index(winner):] + order[:order.index(winner)]
        discards = {winner: self.choose_discard(winner, n)}
        for s in rot[1:]:
            if s in full:
                continue
            if self.is_human(s):
                self.show_hand(s)
                join = ask_yes_no(f"  Slänga exakt {n} kort? (j = ja, n = inga alls och ur spelet för byten): ")
            else:
                w = weak_count(hands[s])
                join = w >= max(1, n - 1)
            if join:
                discards[s] = self.choose_discard(s, n)
                print(f"  {self.names[s]} slänger {n} kort.")
            else:
                print(f"  {self.names[s]} slänger inga kort.")
        self.exchange(discards, rot)
        participants |= set(discards)

        # Byte 2 och 3
        parts = [s for s in rot if s in participants]
        for label in ("Byte 2", "Byte 3"):
            n = self.negotiate(parts, label)
            if n == 0:
                return
            discards = {s: self.choose_discard(s, n) for s in parts}
            for s in parts:
                print(f"  {self.names[s]} slänger {n} kort.")
            self.exchange(discards, rot)

    # ---------- spelfasen ----------
    def ask_value(self):
        while True:
            v = parse_rank(ask("  Vilket värde ska 7orna ha? (2-10, KN, D, K, E): "))
            if v is not None:
                return v
            print("  Ogiltigt värde.")

    def human_lead(self, seat):
        hand = self.hands[seat]
        while True:
            self.show_hand(seat)
            idx = parse_indices(ask("  Du leder. Vilka kort lägger du ut? (index, t.ex. 1 2): "), len(hand))
            if idx is None:
                print("  Ogiltigt val.")
                continue
            cards = [hand[i] for i in idx]
            ok, val = analyse(cards)
            if not ok:
                print("  Alla utlagda kort måste ha samma värde (7or är jokrar).")
                continue
            if val is None:
                if len(cards) == len(hand):
                    return cards, 2
                val = self.ask_value()
            return cards, val

    def bot_lead(self, seat):
        hand = self.hands[seat]
        h = len(hand)
        ok, val = analyse(hand)
        if ok:
            v = val if val is not None else 2
            if h == 1 or v <= 8:
                return list(hand), v  # gå ut
        reals = [c for c in hand if not c.is_seven]
        groups = Counter(c.rank for c in reals)
        best = max(groups, key=lambda r: (r * groups[r], r))
        cards = [c for c in reals if c.rank == best]
        if len(cards) >= h:
            cards = cards[:h - 1]
        return cards, best

    def human_response(self, seat, k, top):
        hand = self.hands[seat]
        print(f"  Bordet: {k} kort, värde att slå: {rank_name(top)}")
        while True:
            self.show_hand(seat)
            s = ask(f"  Lägg {k} kort (index) eller 'l' för att lägga tvingade/lägsta kort: ")
            if s.lower() == "l":
                return forced_play(hand, k, top)
            idx = parse_indices(s, len(hand))
            if idx is None or len(idx) != k:
                print(f"  Ange exakt {k} olika index.")
                continue
            cards = [hand[i] for i in idx]
            kind, _ = classify_play(hand, cards, top)
            if kind is None:
                print(f"  Ogiltigt. Lägg {k} kort av samma värde högre än {rank_name(top)} "
                      f"(7or är jokrar men kan aldrig höja själva). Kan du inte det måste du lägga "
                      f"dina kort som är högre än {rank_name(top)} och fylla upp med dina lägsta (skriv 'l').")
                continue
            return cards

    def bot_response(self, seat, k, top):
        hand = self.hands[seat]
        return bot_choose(hand, k, top)

    def play_phase(self, leader):
        """Spelar tills någon går ut. Returnerar (utgångsspelare, värde, antal kort)."""
        n = self.n
        while True:
            hand = self.hands[leader]
            print(f"\n=== {self.names[leader]} leder ({len(hand)} kort kvar på varje hand) ===")
            cards, top = (self.human_lead(leader) if self.is_human(leader) else self.bot_lead(leader))
            k = len(cards)
            goes_out = k == len(hand)
            for c in cards:
                hand.remove(c)
            if goes_out:
                v = analyse(cards)[1] or 2
                print(f"  {self.names[leader]} lägger ut alla sina kort: {fmt(cards)} och går ut!")
                return leader, v, k
            print(f"  {self.names[leader]} lägger {GROUP_NAMES.get(k, '')}{rank_name(top)}: {fmt(cards)}")
            winner = leader
            for i in range(1, n):
                s = (leader + i) % n
                h = self.hands[s]
                resp = (self.human_response(s, k, top) if self.is_human(s)
                        else self.bot_response(s, k, top))
                kind, val = classify_play(h, resp, top)
                for c in resp:
                    h.remove(c)
                if kind == "capture":
                    top, winner = val, s
                    print(f"  {self.names[s]} lägger {GROUP_NAMES.get(k, '')}{rank_name(val)}: {fmt(resp)} "
                          f"– tar över ledningen")
                elif kind == "match":
                    winner = s
                    print(f"  {self.names[s]} matchar {rank_name(top)} med 7a: {fmt(resp)} – tar över ledningen")
                else:
                    print(f"  {self.names[s]} kan inte höja och lägger: {fmt(resp)}")
            print(f"  {self.names[winner]} vinner rundan och lägger nästa.")
            leader = winner

    # ---------- en hel runda ----------
    def choose_multiplier(self):
        if self.human:
            while True:
                s = ask("Multipel för spelet: 1-10, eller 'h' för dolt kort (2-E): ").lower()
                if s == "h":
                    return "h"
                if s.isdigit() and 1 <= int(s) <= 10:
                    return int(s)
                print("Skriv ett tal 1-10 eller 'h'.")
        return self.rng.choice([1, 2, 3, "h"])

    def play_round(self, number):
        n = self.n
        print("\n" + "=" * 60)
        print(f"RUNDA {number} – giv av {self.names[self.dealer]}")
        print("=" * 60)
        mult = self.choose_multiplier()
        self.new_deck()
        hidden = None
        if mult == "h":
            hidden = self.deck.pop()
            print("Multipeln avgörs av ett undangömt kort (spelet spelas med 51 kort).")
        else:
            print(f"Multipel: x{mult}")

        order = [(self.dealer + 1 + i) % n for i in range(n)]
        self.hands = {s: [] for s in range(n)}
        first = True
        for _ in range(4):
            for s in order:
                c = self.deck.pop()
                self.hands[s].append(c)
                if first:
                    print(f"Första kortet (uppvänt): {c} till {self.names[s]}")
                    first = False
        up = {}
        print("\nFemte kortet delas ut uppvänt:")
        for s in order:
            c = self.deck.pop()
            self.hands[s].append(c)
            up[s] = c
            print(f"  {self.names[s]}: {c}")
        winner, best = order[0], up[order[0]].rank
        for s in order:  # lika värde -> den som fick sitt kort sist vinner
            if up[s].rank >= best:
                winner, best = s, up[s].rank
        print(f"\n{self.names[winner]} vinner floppen och får bestämma.")
        if self.human:
            self.show_hand(0)

        self.run_exchanges(order, winner)

        print("\n" + "-" * 60)
        print("SPELET BÖRJAR")
        print("-" * 60)
        goer, v, goer_k = self.play_phase(winner)

        # poängräkning
        raw = {}
        for s in range(n):
            if s == goer:
                raw[s] = v * goer_k
            else:
                raw[s] = sum(c.points for c in self.hands[s])
        print("\nKvarvarande kort:")
        for s in range(n):
            if s != goer:
                print(f"  {self.names[s]}: {fmt(sorted(self.hands[s], key=sort_key))} = {raw[s]} p")
        if hidden is not None:
            mult_value = hidden.rank
            print(f"\nDolda kortet var {hidden} → multipel x{mult_value}")
        else:
            mult_value = mult
        print(f"\nRundans poäng (multipel x{mult_value}):")
        best_raw = min(raw.values())
        for s in range(n):
            score = raw[s] * mult_value
            self.totals[s] += score
            tag = "  <- VINNARE" if raw[s] == best_raw else ""
            who = " (gick ut)" if s == goer else ""
            print(f"  {self.names[s]:6}{who}: {raw[s]} x {mult_value} = {score}{tag}")
        self.print_totals()
        self.dealer = (self.dealer + 1) % n

    def print_totals(self):
        print("\nSammanlagt (lägst vinner):")
        for s in sorted(range(self.n), key=lambda x: self.totals[x]):
            print(f"  {self.names[s]:6}: {self.totals[s]}")


def main():
    ap = argparse.ArgumentParser(description="Gursch – kortspel")
    ap.add_argument("-n", "--players", type=int, default=4, help="antal spelare 2-6 (standard 4)")
    ap.add_argument("--bots", action="store_true", help="bara datorspelare")
    ap.add_argument("--seed", type=int, default=None)
    ap.add_argument("--rounds", type=int, default=None, help="antal rundor (standard: fråga efter varje)")
    args = ap.parse_args()
    if not 2 <= args.players <= 6:
        ap.error("Antal spelare måste vara 2-6.")

    game = Game(args.players, human=not args.bots, seed=args.seed)
    print("Välkommen till GURSCH! Skriv 'avsluta' vid valfri fråga för att sluta.")
    r = 0
    while True:
        r += 1
        game.play_round(r)
        if args.rounds is not None:
            if r >= args.rounds:
                break
        elif args.bots or not ask_yes_no("\nNy runda? (j/n): "):
            break
    print("\nSlutställning:")
    game.print_totals()


if __name__ == "__main__":
    main()
