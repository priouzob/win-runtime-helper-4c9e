"""Local ECO opening recognition table and prefix matcher (zero external dependencies)."""
from __future__ import annotations

from dataclasses import dataclass
from typing import Iterable, Optional


@dataclass(frozen=True)
class OpeningInfo:
    eco: str
    name: str
    ply_matched: int = 0

    @property
    def label(self) -> str:
        return f"{self.eco} · {self.name}"


# Normalized SAN tuples (strip check/mate '+' '#' suffixes during matching)
_OPENING_BOOK: list[tuple[tuple[str, ...], str, str]] = [
    # --- A: Flank & Uncommon Openings ---
    (("a4",), "A00", "Ouverture Ware"),
    (("g4",), "A00", "Attaque Grob"),
    (("b3",), "A01", "Ouverture Larsen"),
    (("b3", "e5", "Bb2"), "A01", "Ouverture Larsen · Variante Classique"),
    (("b4",), "A00", "Ouverture Orang-Outan (Sokolsky)"),
    (("f4",), "A02", "Ouverture Bird"),
    (("f4", "d5"), "A03", "Ouverture Bird · Variante Classique"),
    (("Nf3",), "A04", "Début Réti"),
    (("Nf3", "d5", "c4"), "A09", "Ouverture Réti"),
    (("c4",), "A10", "Ouverture Anglaise"),
    (("c4", "Nf6", "Nc3", "e6"), "A17", "Anglaise · Anglo-Indienne"),
    (("c4", "e5"), "A20", "Anglaise · Sicilienne inversée"),
    (("c4", "e5", "Nc3", "Nf6"), "A22", "Anglaise · Deux Cavaliers"),
    (("c4", "e5", "Nc3", "Nc6", "Nf3", "Nf6"), "A28", "Anglaise · Quatre Cavaliers"),
    (("c4", "c5"), "A30", "Anglaise · Symétrique"),
    (("d4", "Nf6", "c4", "c5", "d5", "b5"), "A57", "Gambit Benko / Volga"),
    (("d4", "Nf6", "c4", "c5", "d5", "e6"), "A60", "Défense Benoni Moderne"),
    (("d4", "Nf6", "c4", "d6"), "A53", "Défense Vieille Indienne"),
    (("d4", "Nf6", "c4", "e5"), "A51", "Gambit de Budapest"),
    (("d4", "e5"), "A40", "Gambit Englund"),
    (("d4", "Nf6", "Bg5"), "A45", "Attaque Trompowsky"),
    (("d4", "Nf6", "Nf3", "e6", "Bg5"), "A46", "Attaque Torre"),
    (("d4", "f5"), "A80", "Défense Hollandaise"),
    (("d4", "f5", "g3", "Nf6", "Bg2", "g6"), "A87", "Hollandaise · Leningrad"),
    (("d4", "f5", "g3", "Nf6", "Bg2", "e6", "Nf3"), "A90", "Hollandaise · Classique / Stonewall"),

    # --- B: Semi-Open Games (1.e4 non-1...e5) ---
    (("e4", "Nc6"), "B00", "Défense Nimzowitsch"),
    (("e4", "b6"), "B00", "Défense Owen"),
    (("e4", "c6"), "B10", "Défense Caro-Kann"),
    (("e4", "c6", "d4", "d5"), "B12", "Caro-Kann · Ligne Principale"),
    (("e4", "c6", "d4", "d5", "e5"), "B12", "Caro-Kann · Variante d'Avance"),
    (("e4", "c6", "d4", "d5", "exd5", "cxd5"), "B13", "Caro-Kann · Variante d'Échange"),
    (("e4", "c6", "d4", "d5", "exd5", "cxd5", "c4"), "B14", "Caro-Kann · Attaque Panov-Botvinnik"),
    (("e4", "c6", "d4", "d5", "Nc3", "dxe4", "Nxe4", "Bf5"), "B18", "Caro-Kann · Variante Classique"),
    (("e4", "c6", "d4", "d5", "Nc3", "dxe4", "Nxe4", "Nd7"), "B17", "Caro-Kann · Karpov"),
    (("e4", "d5"), "B01", "Défense Scandinave"),
    (("e4", "d5", "exd5", "Qxd5", "Nc3", "Qa5"), "B01", "Scandinave · Variante 3...Da5"),
    (("e4", "d5", "exd5", "Nf6"), "B01", "Scandinave · Moderne 2...Cf6"),
    (("e4", "Nf6"), "B02", "Défense Alekhine"),
    (("e4", "Nf6", "e5", "Nd5", "d4", "d6"), "B04", "Alekhine · Ligne Moderne"),
    (("e4", "g6"), "B06", "Défense Moderne"),
    (("e4", "d6", "d4", "Nf6", "Nc3", "g6"), "B07", "Défense Pirc"),
    (("e4", "d6", "d4", "Nf6", "Nc3", "g6", "f4"), "B09", "Pirc · Attaque Autrichienne"),
    (("e4", "c5"), "B20", "Défense Sicilienne"),
    (("e4", "c5", "d4", "cxd4", "c3"), "B21", "Gambit Smith-Morra"),
    (("e4", "c5", "c3"), "B22", "Sicilienne · Alapine"),
    (("e4", "c5", "Nc3"), "B23", "Sicilienne · Fermée"),
    (("e4", "c5", "Nc3", "Nc6", "f4"), "B23", "Sicilienne · Attaque Grand Prix"),
    (("e4", "c5", "Nf3", "Nc6", "Bb5"), "B30", "Sicilienne · Rossolimo"),
    (("e4", "c5", "Nf3", "Nc6", "Bb5", "g6"), "B31", "Sicilienne · Rossolimo Fianchetto"),
    (("e4", "c5", "Nf3", "Nc6", "d4", "cxd4", "Nxd4"), "B32", "Sicilienne Ouverte"),
    (("e4", "c5", "Nf3", "Nc6", "d4", "cxd4", "Nxd4", "Nf6", "Nc3", "e5"), "B33", "Sicilienne · Sveshnikov"),
    (("e4", "c5", "Nf3", "Nc6", "d4", "cxd4", "Nxd4", "g6"), "B35", "Sicilienne · Dragon Accéléré"),
    (("e4", "c5", "Nf3", "e6", "d4", "cxd4", "Nxd4"), "B40", "Sicilienne · Paulsen / Kan"),
    (("e4", "c5", "Nf3", "d6", "Bb5"), "B51", "Sicilienne · Moscou"),
    (("e4", "c5", "Nf3", "d6", "d4", "cxd4", "Nxd4", "Nf6", "Nc3"), "B56", "Sicilienne Classique"),
    (("e4", "c5", "Nf3", "d6", "d4", "cxd4", "Nxd4", "Nf6", "Nc3", "g6"), "B70", "Sicilienne · Dragon"),
    (("e4", "c5", "Nf3", "d6", "d4", "cxd4", "Nxd4", "Nf6", "Nc3", "g6", "Be3", "Bg7", "f3"), "B76", "Sicilienne · Dragon Attaque Yougoslave"),
    (("e4", "c5", "Nf3", "d6", "d4", "cxd4", "Nxd4", "Nf6", "Nc3", "e6"), "B80", "Sicilienne · Scheveningen"),
    (("e4", "c5", "Nf3", "d6", "d4", "cxd4", "Nxd4", "Nf6", "Nc3", "a6"), "B90", "Sicilienne · Najdorf"),
    (("e4", "c5", "Nf3", "d6", "d4", "cxd4", "Nxd4", "Nf6", "Nc3", "a6", "Be3"), "B90", "Sicilienne · Najdorf (Attaque Anglaise)"),
    (("e4", "c5", "Nf3", "d6", "d4", "cxd4", "Nxd4", "Nf6", "Nc3", "a6", "Bg5"), "B96", "Sicilienne · Najdorf 6.Fg5"),

    # --- C: French Defense & Open Games (1.e4 e5 / 1.e4 e6) ---
    (("e4", "e6"), "C00", "Défense Française"),
    (("e4", "e6", "d4", "d5"), "C01", "Française · Ligne Principale"),
    (("e4", "e6", "d4", "d5", "exd5", "exd5"), "C01", "Française · Variante d'Échange"),
    (("e4", "e6", "d4", "d5", "e5"), "C02", "Française · Variante d'Avance"),
    (("e4", "e6", "d4", "d5", "Nd2"), "C03", "Française · Tarrasch"),
    (("e4", "e6", "d4", "d5", "Nc3", "Nf6"), "C11", "Française · Classique"),
    (("e4", "e6", "d4", "d5", "Nc3", "Bb4"), "C15", "Française · Winawer"),
    (("e4", "e5"), "C20", "Partie Ouverte"),
    (("e4", "e5", "Bc4"), "C23", "Début du Fou"),
    (("e4", "e5", "Nc3"), "C25", "Partie Viennoise"),
    (("e4", "e5", "Nc3", "Nf6", "f4"), "C29", "Viennoise · Gambit"),
    (("e4", "e5", "d4", "exd4", "c3"), "C21", "Gambit Danois"),
    (("e4", "e5", "f4"), "C30", "Gambit du Roi"),
    (("e4", "e5", "f4", "exf4"), "C33", "Gambit du Roi Accepté"),
    (("e4", "e5", "Nf3", "d6"), "C41", "Défense Philidor"),
    (("e4", "e5", "Nf3", "Nf6"), "C42", "Défense Petrov (Russe)"),
    (("e4", "e5", "Nf3", "Nf6", "Nxe5", "Nc6"), "C42", "Gambit Stafford"),
    (("e4", "e5", "Nf3", "Nc6", "c3"), "C44", "Ouverture Ponziani"),
    (("e4", "e5", "Nf3", "Nc6", "d4"), "C44", "Partie Écossaise"),
    (("e4", "e5", "Nf3", "Nc6", "d4", "exd4", "Nxd4", "Bc5"), "C45", "Écossaise · Classique"),
    (("e4", "e5", "Nf3", "Nc6", "d4", "exd4", "Nxd4", "Nf6", "Nxc6"), "C45", "Écossaise · Variante Mieses"),
    (("e4", "e5", "Nf3", "Nc6", "d4", "exd4", "c3"), "C44", "Gambit Göring"),
    (("e4", "e5", "Nf3", "Nc6", "Nc3", "Nf6"), "C47", "Partie des Quatre Cavaliers"),
    (("e4", "e5", "Nf3", "Nc6", "Bc4"), "C50", "Partie Italienne"),
    (("e4", "e5", "Nf3", "Nc6", "Bc4", "Bc5"), "C50", "Italienne · Giuoco Piano"),
    (("e4", "e5", "Nf3", "Nc6", "Bc4", "Bc5", "d3"), "C50", "Italienne · Giuoco Pianissimo"),
    (("e4", "e5", "Nf3", "Nc6", "Bc4", "Bc5", "b4"), "C51", "Gambit Evans"),
    (("e4", "e5", "Nf3", "Nc6", "Bc4", "Bc5", "c3"), "C53", "Giuoco Piano · Ligne Principale"),
    (("e4", "e5", "Nf3", "Nc6", "Bc4", "Be7"), "C50", "Défense Hongroise"),
    (("e4", "e5", "Nf3", "Nc6", "Bc4", "Nf6"), "C55", "Défense des Deux Cavaliers"),
    (("e4", "e5", "Nf3", "Nc6", "Bc4", "Nf6", "d3"), "C55", "Deux Cavaliers · Ligne Calme"),
    (("e4", "e5", "Nf3", "Nc6", "Bc4", "Nf6", "Ng5"), "C57", "Deux Cavaliers · Attaque Fried Liver"),
    (("e4", "e5", "Nf3", "Nc6", "Bb5"), "C60", "Partie Espagnole (Ruy Lopez)"),
    (("e4", "e5", "Nf3", "Nc6", "Bb5", "Nf6"), "C65", "Espagnole · Défense de Berlin"),
    (("e4", "e5", "Nf3", "Nc6", "Bb5", "a6", "Bxc6"), "C68", "Espagnole · Variante d'Échange"),
    (("e4", "e5", "Nf3", "Nc6", "Bb5", "a6", "Ba4", "Nf6", "O-O"), "C78", "Espagnole · Morphy Fermée"),
    (("e4", "e5", "Nf3", "Nc6", "Bb5", "a6", "Ba4", "Nf6", "O-O", "Nxe4"), "C80", "Espagnole · Variante Ouverte"),
    (("e4", "e5", "Nf3", "Nc6", "Bb5", "a6", "Ba4", "Nf6", "O-O", "Be7"), "C84", "Espagnole · Fermée"),

    # --- D: Closed & Semi-Closed Games (1.d4 d5 / Grünfeld) ---
    (("d4", "d5"), "D00", "Partie Fermée (1.d4 d5)"),
    (("d4", "d5", "Bf4"), "D02", "Système de Londres"),
    (("d4", "d5", "Nf3", "Nf6", "Bf4"), "D02", "Système de Londres"),
    (("d4", "Nf6", "Nf3", "d5", "Bf4"), "D02", "Système de Londres"),
    (("d4", "d5", "e3", "Nf6", "Bd3"), "D00", "Système Colle"),
    (("d4", "d5", "Nc3", "Nf6", "Bg5"), "D01", "Attaque Richter-Veresov"),
    (("d4", "d5", "e4"), "D00", "Gambit Blackmar-Diemer"),
    (("d4", "d5", "c4"), "D06", "Gambit Dame"),
    (("d4", "d5", "c4", "Nc6"), "D06", "Gambit Dame · Chigorin"),
    (("d4", "d5", "c4", "e5"), "D08", "Contre-Gambit Albin"),
    (("d4", "d5", "c4", "c6"), "D10", "Défense Slave"),
    (("d4", "d5", "c4", "c6", "Nf3", "Nf6", "Nc3", "dxc4"), "D15", "Défense Slave Acceptée"),
    (("d4", "d5", "c4", "dxc4"), "D20", "Gambit Dame Accepté"),
    (("d4", "d5", "c4", "e6"), "D30", "Gambit Dame Refusé"),
    (("d4", "d5", "c4", "e6", "Nc3", "Nf6", "Bg5"), "D50", "Gambit Dame Refusé · Classique"),
    (("d4", "d5", "c4", "e6", "Nf3", "Nf6", "Nc3", "c6"), "D43", "Défense Semi-Slave"),
    (("d4", "d5", "c4", "e6", "Nc3", "c5"), "D32", "Défense Tarrasch"),
    (("d4", "Nf6", "c4", "g6", "Nc3", "d5"), "D80", "Défense Grünfeld"),
    (("d4", "Nf6", "c4", "g6", "Nc3", "d5", "cxd5", "Nxd5", "e4"), "D85", "Grünfeld · Variante d'Échange"),

    # --- E: Indian Defenses ---
    (("d4", "Nf6"), "A45", "Défense Indienne"),
    (("d4", "Nf6", "Bf4"), "A45", "Système de Londres (vs Cf6)"),
    (("d4", "Nf6", "c4", "e6", "g3"), "E00", "Ouverture Catalane"),
    (("d4", "Nf6", "c4", "e6", "Nf3", "d5", "g3"), "E06", "Catalane · Fermée"),
    (("d4", "Nf6", "c4", "e6", "Nf3", "b6"), "E12", "Défense Ouest-Indienne"),
    (("d4", "Nf6", "c4", "e6", "Nc3", "Bb4"), "E20", "Défense Nimzo-Indienne"),
    (("d4", "Nf6", "c4", "e6", "Nc3", "Bb4", "e3"), "E40", "Nimzo-Indienne · Rubinstein"),
    (("d4", "Nf6", "c4", "e6", "Nc3", "Bb4", "Qc2"), "E32", "Nimzo-Indienne · Classique"),
    (("d4", "Nf6", "c4", "g6", "Nc3", "Bg7"), "E60", "Défense Est-Indienne"),
    (("d4", "Nf6", "c4", "g6", "Nc3", "Bg7", "e4", "d6", "Nf3", "O-O"), "E90", "Est-Indienne · Classique"),
    (("d4", "Nf6", "c4", "g6", "Nc3", "Bg7", "e4", "d6", "f3"), "E80", "Est-Indienne · Sämisch"),
]


def _norm_san(san: str) -> str:
    return san.strip().rstrip("+#?!")


def identify_opening(san_moves: Iterable[str]) -> Optional[OpeningInfo]:
    """Return the deepest matching ECO opening for a SAN move sequence."""
    normalized = tuple(_norm_san(m) for m in san_moves if m)
    if not normalized:
        return None
    # Restrict prefix match to first 24 plies (opening phase)
    head = normalized[:24]
    best: Optional[OpeningInfo] = None
    for seq, eco, name in _OPENING_BOOK:
        n = len(seq)
        if len(head) >= n and head[:n] == seq:
            if best is None or n > best.ply_matched:
                best = OpeningInfo(eco=eco, name=name, ply_matched=n)
    return best
