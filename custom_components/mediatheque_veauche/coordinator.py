"""Obtention et mise en cache des données, hors de toute classe d'entité.

Ce code vivait dans une closure de `sensor.async_setup_entry`. Il y était
**intestable** : `sensor.py` n'est pas importable sous les mocks de
`tests/conftest.py`, parce que `class _MediathequeBase(CoordinatorEntity,
SensorEntity)` lève un conflit de métaclasse quand les deux bases sont des
MagicMock. Tout ce qui décide de ce que voit l'utilisateur quand le portail est
indisponible — repli sur cache, marquage de fraîcheur, ré-authentification —
n'était donc couvert que par relecture.

Ce module n'hérite de rien et n'importe que des symboles simulables, ce qui le
rend importable sous les mocks. Même motif que `_async_extend_loan` dans
`__init__.py`, sorti de sa closure pour la même raison.
"""
from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import date
from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryAuthFailed
from homeassistant.helpers.storage import Store
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed
from homeassistant.util import dt as dt_util

from .const import DOMAIN
from .dates import with_days_left
from .read_status import ReadStatus, loan_key, with_read_flags
from .scraper import InvalidCredentialsError, MediathequeVeaucheClient

_LOGGER = logging.getLogger(__name__)

STORAGE_VERSION = 1


class UnconfirmedDropError(Exception):
    """La page lue compte moins de prêts que la précédente, sans confirmation."""


@dataclass
class MediathequeRuntimeData:
    """Ce que l'intégration garde en mémoire pour un compte.

    Porté par `entry.runtime_data` et non par `hass.data[DOMAIN][entry_id]` :
    c'est ce que Home Assistant prévoit depuis 2024.6, et ça supprime deux
    servitudes. Le dictionnaire global devait être vidé à la main au
    déchargement — HA supprime `runtime_data` lui-même — et une entrée jamais
    chargée y laissait son client jusqu'au redémarrage, ce qui suffisait à
    empêcher le retrait du service `extend_loan`.

    `coordinator` est posé par la plateforme sensor, qui le construit : il
    n'existe pas encore quand async_setup_entry remplit le reste.
    """

    client: MediathequeVeaucheClient
    username: str
    coordinator: DataUpdateCoordinator | None = None


type MediathequeConfigEntry = ConfigEntry[MediathequeRuntimeData]


def _is_number(value: object) -> bool:
    """Nombre exploitable pour une comparaison (None accepté, bool refusé)."""
    return value is None or (isinstance(value, (int, float)) and not isinstance(value, bool))


def is_valid_payload(data: object) -> bool:
    """Vérifie qu'un payload (souvent relu du cache disque) a la forme attendue.

    Le Store versionne le conteneur, pas le contenu : un cache écrit par une
    version antérieure peut manquer de clés et faire lever les sensors à chaque
    écriture d'état. Mieux vaut l'ignorer que casser l'intégration.
    """
    if not isinstance(data, dict):
        return False
    membres = data.get("membres")
    if not isinstance(membres, dict):
        return False
    for loans in membres.values():
        if not isinstance(loans, list):
            return False
        for loan in loans:
            if not isinstance(loan, dict):
                return False
            # days_left n'est plus relu du cache — with_days_left l'écrase —
            # mais un cache hérité en contient, et un format qui aurait dérivé
            # à ce point sur une clé connue n'est pas un cache de confiance.
            # None passe : c'est la forme du cache écrit depuis 3.7.
            if not _is_number(loan.get("days_left")):
                return False
    subscription = data.get("subscription")
    return subscription is None or isinstance(subscription, dict)


async def async_take_over_legacy_cache(hass: HomeAssistant, username: str) -> dict:
    """Récupère le cache de l'ancien nom de fichier, puis le supprime.

    Se tromper ici ne coûte qu'un cycle de rafraîchissement, jamais de
    l'historique : à défaut, le coordinator repart simplement à vide.
    """
    legacy = Store(hass, STORAGE_VERSION, f"{DOMAIN}_{username}_cache")
    try:
        data = await legacy.async_load() or {}
        if data:
            _LOGGER.info("Reprise du cache disque hérité de %s", username)
            await legacy.async_remove()
        return data
    except Exception:
        _LOGGER.exception("Reprise du cache hérité impossible")
        return {}


async def async_load_cache(hass: HomeAssistant, store: Store, username: str) -> dict:
    """Relit le cache disque, en écartant ce qui n'est pas exploitable."""
    cached = await store.async_load() or {}
    if not cached:
        cached = await async_take_over_legacy_cache(hass, username)
    if not isinstance(cached, dict):
        _LOGGER.warning("Cache disque corrompu (conteneur %s), ignoré", type(cached).__name__)
        return {}
    if cached.get("data") is not None and not is_valid_payload(cached["data"]):
        _LOGGER.warning(
            "Cache disque au format inattendu (écrit par une version antérieure ?), ignoré"
        )
        cached.pop("data", None)
        cached.pop("last_success", None)
    return cached


def with_derived(data: dict, today: date, read_keys: set[str]) -> dict:
    """Tous les champs dérivés, en un seul appel.

    Les trois chemins qui servent des données — fetch réussi, repli sur cache,
    pré-remplissage au démarrage — doivent appliquer **les mêmes** dérivations.
    Les appeler une par une à chacun des trois endroits est précisément la
    forme qui laisse un chemin en oublier une, en silence et sans que rien en
    CI ne le voie : le seul symptôme serait un badge manquant sur le rendu qui
    suit un redémarrage.
    """
    return with_read_flags(with_days_left(data, today), read_keys)


def loan_keys(data: dict) -> list[str]:
    """Clés des prêts d'un payload, triées pour comparer deux lectures.

    Liste et non ensemble : deux enfants peuvent emprunter le même titre, et
    n'en voir plus qu'un est aussi une baisse.
    """
    return sorted(
        loan_key(loan) or ""
        for loans in (data.get("membres") or {}).values()
        for loan in loans
    )


class MediathequeDataSource:
    """Méthode de mise à jour du coordinator, et le cache qui va avec.

    `state` est partagé avec le capteur « Dernière mise à jour » : il le lit
    pour sa valeur. `coordinator` est posé après coup par l'appelant, le
    coordinator ayant besoin de `async_update` pour être construit. Il ne sert
    qu'au repli sur cache, qui doit repartir des données en mémoire pour
    conserver les prolongations marquées depuis le dernier fetch.
    """

    def __init__(
        self,
        hass: HomeAssistant,
        client: Any,
        store: Store,
        cached: dict,
        state: dict,
        read_status: ReadStatus,
    ) -> None:
        self.hass = hass
        self.client = client
        self.store = store
        self.cached = cached
        self.state = state
        # Requis, jamais optionnel : un défaut à None ferait servir un jeu de
        # clés vide si l'appelant oubliait de le passer, donc aucun livre
        # jamais marqué lu — sans erreur, sans log, et avec la CI au vert.
        self.read_status = read_status
        self.coordinator: Any = None
        # Prêts de la dernière lecture en baisse, en attente de confirmation.
        self._unconfirmed: list[str] | None = None

    def _today(self) -> date:
        """Date du jour dans le fuseau de Home Assistant, pas celui de l'hôte."""
        return dt_util.now().date()

    def _refuse_unconfirmed_drop(self, raw: dict) -> None:
        """Lève si `raw` perd des prêts et que rien ne l'a encore confirmé.

        Le portail sert parfois une page authentifiée, titulaire compris, où
        il manque une partie des prêts ou tous. Rien ne la distingue d'un vrai
        retour de livres, sinon qu'elle ne se répète pas : une baisse n'est
        donc acceptée que si deux lectures réussies donnent la même liste.
        """
        known = self.cached.get("data")
        seen = loan_keys(raw)
        if not known or len(seen) >= len(loan_keys(known)) or seen == self._unconfirmed:
            self._unconfirmed = None
            return
        self._unconfirmed = seen
        raise UnconfirmedDropError(
            f"{len(seen)} emprunt(s) lu(s) contre {len(loan_keys(known))} connu(s), "
            "la prochaine lecture confirmera ou non cette baisse"
        )

    async def async_update(self) -> dict:
        """Récupère les données, avec repli sur le cache disque."""
        try:
            raw = await self.hass.async_add_executor_job(self.client.fetch_all)
            self._refuse_unconfirmed_drop(raw)
            if raw.get("subscription") is None:
                # None : page des cotisations illisible cette fois-ci. Une page
                # lue mais sans date donne un dict, et efface bien l'ancienne.
                known = self.cached.get("data") or {}
                raw = {**raw, "subscription": known.get("subscription")}
            self.state["last_success"] = dt_util.utcnow().isoformat()
            # Le cache disque reçoit la sortie brute du scraper : y écrire les
            # marqueurs de fraîcheur — ou les délais, qui dépendent du jour —
            # les figerait pour la prochaine relecture.
            self.cached["data"] = raw
            self.cached["last_success"] = self.state["last_success"]
            await self.store.async_save(self.cached)
            data = with_derived(raw, self._today(), self.read_status.keys)
            _LOGGER.info(
                "Données récupérées: %d emprunts, %d à rendre cette semaine, %d en retard",
                data.get("total", 0),
                data.get("due_this_week", 0),
                data.get("overdue", 0),
            )
            return {**data, "last_success": self.state["last_success"], "fetch_ok": True}
        except InvalidCredentialsError as err:
            # Pas de repli sur le cache : réessayer ne servira à rien, et
            # continuer à servir des données périmées masquerait le vrai
            # problème. ConfigEntryAuthFailed déclenche la notification
            # « Reconfigurer » de Home Assistant.
            _LOGGER.warning("Identifiants refusés par la médiathèque: %s", err)
            raise ConfigEntryAuthFailed(str(err)) from err
        except Exception as err:
            _LOGGER.warning("Échec de la mise à jour des données: %s", err)
            if self.cached.get("data"):
                _LOGGER.info(
                    "Utilisation des données en cache (dernier fetch: %s)",
                    self.state["last_success"],
                )
                # Copie marquée : sans horodatage d'échec, le payload serait
                # identique au cycle précédent, HA dédoublonnerait l'écriture
                # d'état et la carte n'aurait aucun moyen de savoir que les
                # données affichées sont périmées.
                # coordinator.data plutôt que cached["data"] : il porte les
                # prolongations marquées en mémoire depuis le dernier fetch.
                current = self.coordinator.data if self.coordinator else None
                base = current if current else self.cached["data"]
                # Recalculé ici aussi : c'est le seul chemin où les données
                # peuvent traverser un minuit sans nouveau scrape.
                return {
                    **with_derived(base, self._today(), self.read_status.keys),
                    "last_success": self.state["last_success"],
                    "fetch_ok": False,
                    "last_error_at": dt_util.utcnow().isoformat(),
                }
            raise UpdateFailed(f"Error fetching library data: {err}") from err
