/* XPENG Data — local datastore panel for the xpengtk integration.
 *
 * One custom element, no build step, no framework: the panel is a view over
 * /api/xpeng/cardata/* and every number in it comes from the integration's
 * SQLite store. Styling follows the xpengcardata app (indigo accent, rounded
 * cards, muted labels) but uses Home Assistant's own background where it can,
 * so it does not fight the theme.
 */
(() => {
  const ENDPOINT = "xpeng/cardata";

  // Basemap. Esri's street tiles: no key, and they answer whatever user agent a
  // panel or an app's WebView sends. openstreetmap.org's own tile server does
  // not: it answers non-browser clients with a 403 "Access blocked - not
  // following tile usage policy" tile (reported 2026-12-13 on the route page),
  // which is their policy working as intended - the volunteer servers are not
  // for apps. This is the panel's only network dependency; point TILE_URL at
  // another raster source to change it ({z}/{y}/{x} order here, not {z}/{x}/{y}).
  const TILE_URL =
    "https://server.arcgisonline.com/ArcGIS/rest/services/" +
    "World_Street_Map/MapServer/tile/{z}/{y}/{x}";
  const TILE_ATTRIBUTION =
    'Tiles &copy; <a href="https://www.esri.com/">Esri</a> &mdash; Esri, HERE, ' +
    'Garmin, &copy; <a href="https://www.openstreetmap.org/copyright">' +
    'OpenStreetMap</a> contributors';

  const TABS = [
    ["overview", "Overview"],
    ["trips", "Trips"],
    ["charging", "Charging"],
    ["battery", "Battery"],
    ["parked", "Parked"],
    ["reports", "Reports"],
    ["import", "Backfill"],
  ];

  const esc = (value) => String(value ?? "").replace(/[&<>"']/g, (c) => (
    { "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]
  ));

  /* ── translations ───────────────────────────────────────── */

  // Keyed by the English text, like the vehicle card: a missing entry falls back
  // to English. One entry per line - tests/test_cardata_panel.py reads them. A
  // value may be a set of plural forms, picked from {n} by Intl.PluralRules.
  const I18N = {
    fr: {
      "Overview": "Aperçu",
      "Trips": "Trajets",
      "Charging": "Charge",
      "Battery": "Batterie",
      "Parked": "Stationnement",
      "Reports": "Rapports",
      "Backfill": "Import",
      "{h}h {m}m": "{h} h {m} min",
      "{h}h": "{h} h",
      "{m}m": "{m} min",
      "{n}d": "{n} j",
      "All": "Tout",
      "never": "jamais",
      "just now": "à l'instant",
      "{n} min ago": "il y a {n} min",
      "{n} h ago": "il y a {n} h",
      "{n} d ago": "il y a {n} j",
      "No data in this period.": "Aucune donnée sur cette période.",
      "{label} over time": "{label} au fil du temps",
      "{label} per day": "{label} par jour",
      "{label} curve": "Courbe {label}",
      "This trip has no GPS track. The car did not report a position while it was sampled.": "Ce trajet n'a pas de trace GPS. La voiture n'a transmis aucune position pendant l'enregistrement.",
      "Trip route": "Itinéraire du trajet",
      "Start": "Départ",
      "End": "Arrivée",
      "{n} position": "{n} position",
      "{n} positions": {"one": "{n} position", "other": "{n} positions"},
      "Not enough samples for a curve.": "Pas assez de relevés pour tracer une courbe.",
      "{duration} moving": "{duration} en mouvement",
      "{duration} elapsed": "{duration} au total",
      "est.": "est.",
      "kW peak": "kW max",
      "Stop recording new trips and samples? Existing data is kept.": "Arrêter d'enregistrer les nouveaux trajets et relevés ? Les données existantes sont conservées.",
      "Could not stop recording: {error}": "Impossible d'arrêter l'enregistrement : {error}",
      "Could not enable recording: {error}": "Impossible d'activer l'enregistrement : {error}",
      "Energy rate per kWh (e.g. 0.32). Leave blank to hide cost figures.": "Tarif de l'énergie par kWh (par exemple 0.32, avec un point). Laissez vide pour masquer les coûts.",
      "Enter a rate between 0 and 10 per kWh.": "Saisissez un tarif entre 0 et 10 par kWh, avec un point comme séparateur décimal.",
      "Could not save the rate: {error}": "Impossible d'enregistrer le tarif : {error}",
      "Enter the total paid (0 for free), or leave it empty to use the rate.": "Saisissez le total payé (0 si gratuit), ou laissez vide pour utiliser le tarif.",
      "Could not save the cost: {error}": "Impossible d'enregistrer le coût : {error}",
      "Reading the local store…": "Lecture des données locales…",
      "Local data · recorded by xpengtk": "Données locales · enregistrées par xpengtk",
      "{n} samples": {"one": "{n} relevé", "other": "{n} relevés"},
      "charging": "en charge",
      "no live reading yet": "aucun relevé en direct pour le moment",
      "Refresh": "Actualiser",
      "Local recording is off": "L'enregistrement local est désactivé",
      "The car entities still work. Turning recording on builds trips, charges and reports from the telemetry Home Assistant already receives. Data stays in this Home Assistant instance.": "Les entités de la voiture fonctionnent toujours. L'enregistrement permet de constituer les trajets, les charges et les rapports à partir de la télémétrie que Home Assistant reçoit déjà. Les données restent dans cette instance de Home Assistant.",
      "Turn on local recording": "Activer l'enregistrement local",
      "Loading…": "Chargement…",
      "Distance": "Distance",
      "{n} trip": "{n} trajet",
      "{n} trips": {"one": "{n} trajet", "other": "{n} trajets"},
      "{n} charge": "{n} charge",
      "{n} charges": {"one": "{n} charge", "other": "{n} charges"},
      "{n} sessions": {"one": "{n} session", "other": "{n} sessions"},
      "{n} recorded": {"one": "{n} enregistrement", "other": "{n} enregistrements"},
      "Energy charged": "Énergie chargée",
      "Efficiency": "Consommation",
      "from trips with energy": "sur les trajets dont l'énergie est connue",
      "Cost": "Coût",
      "Set an energy rate": "Définir un tarif de l'énergie",
      "saved charge totals or the rate": "totaux saisis ou tarif",
      "costs in more than one currency": "coûts en plusieurs devises",
      "{n} charges without a price": "{n} charges sans prix",
      "includes rate-based estimates on {n} kWh": "inclut des estimations au tarif sur {n} kWh",
      "mixed": "mixte",
      "one recorded position": "une position enregistrée",
      "Range": "Autonomie",
      "Odometer": "Compteur kilométrique",
      "Charging at": "En charge à",
      "Last update": "Dernière mise à jour",
      "all recorded time": "toute la période enregistrée",
      "last {n} days": "{n} derniers jours",
      "kWh per day": "kWh par jour",
      "Recent trips": "Trajets récents",
      "All trips →": "Tous les trajets →",
      "No trips recorded yet.": "Aucun trajet enregistré pour le moment.",
      "Recent charges": "Charges récentes",
      "All charges →": "Toutes les charges →",
      "No charges recorded yet.": "Aucune charge enregistrée pour le moment.",
      "Highlights": "Records",
      "Longest trip": "Trajet le plus long",
      "Biggest charge": "Plus grosse charge",
      "Fastest charge": "Charge la plus rapide",
      "Energy": "Énergie",
      "Trip log": "Journal des trajets",
      "No trips yet. Recording starts from now; a drive appears here after it ends.": "Aucun trajet pour le moment. L'enregistrement commence maintenant ; un trajet apparaît ici une fois terminé.",
      "Charges": "Charges",
      "saved totals or {rate}/kWh": "totaux saisis ou {rate}/kWh",
      "saved totals, or set a rate": "totaux saisis, ou définissez un tarif",
      "Charging sessions": "Sessions de charge",
      "No charges yet. A session is recorded when the car reports charging power or state.": "Aucune charge pour le moment. Une session est enregistrée lorsque la voiture transmet une puissance ou un état de charge en cours.",
      "Right now": "En ce moment",
      "Plugged in": "Branchée",
      "yes": "oui",
      "no": "non",
      "Updated": "Mise à jour",
      "Tyres": "Pneus",
      "from the last export": "d'après le dernier export",
      "Front left": "Avant gauche",
      "Front right": "Avant droit",
      "Rear left": "Arrière gauche",
      "Rear right": "Arrière droit",
      "Pack health needs a capacity measurement the car does not report to this integration; range and charge behaviour are shown instead.": "L'état de santé de la batterie nécessite une mesure de capacité que la voiture ne transmet pas à cette intégration ; l'autonomie et les habitudes de charge sont affichées à la place.",
      "Charging habits": "Habitudes de charge",
      "SoC at plug-in": "niveau de batterie au branchement",
      "Average start": "Début moyen",
      "Average finish": "Fin moyenne",
      "Sessions": "Sessions",
      "Charge mix": "Répartition des charges",
      "AC sessions": "Sessions AC",
      "DC sessions": "Sessions DC",
      "Usable pack": "Capacité utile",
      "not set": "non définie",
      "Measured capacity": "Capacité mesurée",
      "Pack voltage": "Tension de la batterie",
      "not reported": "non transmis",
      "on": "activé",
      "off": "désactivé",
      "higher": "plus élevée",
      "lower": "plus faible",
      "no clear difference": "pas de différence nette",
      "not enough data": "données insuffisantes",
      "Drain while parked": "Décharge à l'arrêt",
      "{n} kWh estimated": "{n} kWh estimés",
      "Rate": "Rythme",
      "%/day": "%/jour",
      "kWh/day": "kWh/jour",
      "Parked time": "Temps à l'arrêt",
      "set an energy rate to price it": "définissez un tarif pour la chiffrer",
      "at the configured rate": "au tarif configuré",
      "Wakes": "Réveils",
      "{rate}/day · {n} by this integration": "{rate}/jour · {n} par cette intégration",
      "not recorded yet": "pas encore enregistrés",
      "Parked now": "Actuellement à l'arrêt",
      "Last reading": "Dernier relevé",
      "since {date}": "depuis {date}",
      "Drained this park": "Perdu pendant cet arrêt",
      "Wakes this park": "Réveils pendant cet arrêt",
      "12 V socket": "Prise 12 V",
      "A/C or heating": "Climatisation ou chauffage",
      "Cabin": "Habitacle",
      "Battery preheating": "Préchauffage batterie",
      "Drain per day": "Décharge par jour",
      "kWh lost while parked": "kWh perdus à l'arrêt",
      "% lost while parked": "% perdus à l'arrêt",
      "Likely causes": "Causes probables",
      "what separates the sessions": "ce qui distingue les stationnements",
      "no comparison possible yet": "aucune comparaison possible pour le moment",
      "No park sessions long enough to compare yet.": "Aucun stationnement assez long pour une comparaison.",
      "Condition": "Condition",
      "On %/day": "Avec, %/jour",
      "Off %/day": "Sans, %/jour",
      "Difference": "Différence",
      "{on} on · {off} off": "{on} avec · {off} sans",
      "12 V socket (trunk power)": "Prise 12 V (alimentation du coffre)",
      "Cabin {n} °C or hotter": "Habitacle à {n} °C ou plus",
      "{label}: {delta} %/day more drain than when it is off ({on} h on vs {off} h off).": "{label} : {delta} %/jour de décharge en plus que sans ({on} h avec, {off} h sans).",
      "{label}: {delta} %/day less drain than when it is off ({on} h on vs {off} h off).": "{label} : {delta} %/jour de décharge en moins que sans ({on} h avec, {off} h sans).",
      "No recorded condition separates the park sessions yet; the drain shown is the car's standby load.": "Aucune condition enregistrée ne distingue encore les stationnements ; la décharge affichée est la consommation en veille de la voiture.",
      "A comparison needs at least two long parks with the cause signal reported for most of each; until then the drain shown is the total, not an attributed one.": "Une comparaison nécessite au moins deux longs stationnements avec un signal de cause transmis pendant la majeure partie de chacun ; d'ici là, la décharge affichée est le total, sans cause attribuée.",
      "Rates compare whole park sessions of four hours or more; charge is reported in whole percent, so shorter sessions cannot resolve the standby drain. Conditions overlap and are not switched at random, so a difference is an association, not proof of cause.": "Les rythmes comparent des stationnements entiers de quatre heures ou plus ; le niveau de batterie étant transmis en pourcentage entier, des durées plus courtes ne permettent pas de mesurer la décharge en veille. Les conditions se chevauchent et ne sont pas activées au hasard : une différence est une corrélation, pas la preuve d'une cause.",
      "X-Guard and the 12 V socket": "X-Guard et la prise 12 V",
      "sessions of 4 h or more": "stationnements de 4 h ou plus",
      "Both were…": "État des deux",
      "X-Guard + 12 V socket": "X-Guard + prise 12 V",
      "X-Guard only": "X-Guard seul",
      "12 V socket only": "Prise 12 V seule",
      "neither recorded": "aucun des deux",
      "Hours": "Heures",
      "Drain": "Décharge",
      "Park sessions": "Stationnements",
      "{n} excluded as likely drives": {"one": "{n} exclu (trajet probable)", "other": "{n} exclus (trajets probables)"},
      "No park session yet. A car left standing for half an hour appears here.": "Aucun stationnement pour le moment. Une voiture à l'arrêt depuis une demi-heure apparaît ici.",
      "Drain is the charge the car reported at the end minus the start of a park; XPENG reports whole percent, so it is an estimate. A session whose rate is too fast to be standby drain is shown but left out of the totals.": "La décharge est l'écart de niveau de batterie transmis par la voiture entre le début et la fin d'un stationnement ; XPENG transmet des pourcentages entiers, c'est donc une estimation. Un stationnement dont le rythme est trop rapide pour une décharge en veille est affiché, mais exclu des totaux.",
      "Cause signals": "Signaux de cause",
      "X-Guard, the 12 V socket, climate and battery preheating are recorded from {date}. Sessions before that show drain only.": "X-Guard, la prise 12 V, la climatisation et le préchauffage de la batterie sont enregistrés depuis le {date}. Les stationnements antérieurs n'affichent que la décharge.",
      "No cause signal has been recorded yet — only drain. This build stores X-Guard, the 12 V socket, climate and battery preheating from the next sample onward.": "Aucun signal de cause n'a encore été enregistré, seulement la décharge. Cette version enregistre X-Guard, la prise 12 V, la climatisation et le préchauffage de la batterie dès le prochain relevé.",
      "{n} wake-ups in {hours} parked hours; {asked} asked for by this integration.": {"one": "{n} réveil en {hours} h de stationnement, dont {asked} demandé par cette intégration.", "other": "{n} réveils en {hours} h de stationnement, dont {asked} demandés par cette intégration."},
      "{n} wake-ups in {hours} parked hours ({rate}/day); {asked} asked for by this integration.": {"one": "{n} réveil en {hours} h de stationnement ({rate}/jour), dont {asked} demandé par cette intégration.", "other": "{n} réveils en {hours} h de stationnement ({rate}/jour), dont {asked} demandés par cette intégration."},
      "No wake-up recorded yet: a wake needs a full state after at least ten minutes without one.": "Aucun réveil enregistré pour le moment : un réveil correspond à un état complet reçu après au moins dix minutes sans en recevoir.",
      "A wake is a full state after at least ten minutes without one, so the same event is counted once however long the car stays awake. A wake caused by a force-upload from this integration is counted as such; a wake caused by a key or phone left close enough to keep the car awake looks the same as one caused by the app.": "Un réveil est un état complet reçu après au moins dix minutes sans en recevoir ; un même événement n'est donc compté qu'une fois, quelle que soit la durée d'éveil de la voiture. Un réveil causé par un téléversement forcé de cette intégration est compté comme tel ; un réveil causé par une clé ou un téléphone resté assez près pour maintenir la voiture éveillée ne se distingue pas d'un réveil causé par l'application.",
      "A/C": "Climatisation",
      "Heating": "Chauffage",
      "Climate": "Climatisation",
      "preheat": "préchauffage",
      "now": "en cours",
      "short": "court",
      "likely a drive": "trajet probable",
      "{n} wake": "{n} réveil",
      "{n} wakes": "{n} réveils",
      "wakes not recorded": "réveils non enregistrés",
      "cabin max {n} °C": "habitacle max {n} °C",
      "Backfill is unavailable": "L'import est indisponible",
      "Turn local recording on first; the importer shares its database.": "Activez d'abord l'enregistrement local ; l'import utilise la même base de données.",
      "Local recording is on": "L'enregistrement local est activé",
      "Every trip, charge and sample below is being written to {path}. Turning it off keeps everything already recorded and leaves the car entities alone.": "Tous les trajets, charges et relevés ci-dessous sont enregistrés dans {path}. La désactivation conserve tout ce qui est déjà enregistré et ne touche pas aux entités de la voiture.",
      "Turn off recording": "Désactiver l'enregistrement",
      "Get the export from XPENG": "Obtenir l'export auprès de XPENG",
      "Request it at {site} signed in as the <strong>vehicle owner's account</strong> — not the shared account this integration uses. XPENG emails a download link; save the ZIP and put it below. No XPENG login is needed here.": "Demandez-le sur {site} en étant connecté avec le <strong>compte du propriétaire du véhicule</strong>, et non le compte partagé utilisé par cette intégration. XPENG envoie un lien de téléchargement par e-mail ; enregistrez le ZIP et déposez-le ci-dessous. Aucune connexion à XPENG n'est nécessaire ici.",
      "Upload a ZIP": "Envoyer un ZIP",
      "max 250 MB": "250 Mo max.",
      "Upload and import": "Envoyer et importer",
      "The file is kept in the watched folder under {folder} after parsing.": "Après analyse, le fichier est conservé dans {folder}, à l'intérieur du dossier surveillé.",
      "Watched folder": "Dossier surveillé",
      "importing {file}…": "import de {file}…",
      "{n} waiting": "{n} en attente",
      "Scan now": "Analyser maintenant",
      "Change folder": "Changer de dossier",
      "Sync your Google Drive archive into this folder (for example {command}) and the next scan imports it.": "Synchronisez votre archive Google Drive dans ce dossier (par exemple {command}) ; la prochaine analyse l'importera.",
      "Imported": "Importé",
      "{files} files · {trips} trips · {charges} charges · {rows} archive rows": "Fichiers : {files} · trajets : {trips} · charges : {charges} · lignes d'archive : {rows}",
      "File": "Fichier",
      "When": "Date",
      "Archive": "Archive",
      "Skipped": "Ignorés",
      "Seconds": "Secondes",
      "failed": "échec",
      "Showing the latest {n} of {total} import runs; the others are already in the charts.": "Affichage des {n} derniers imports sur {total} ; les autres sont déjà dans les graphiques.",
      "No ZIP imported yet. Backfilled rows appear in Trips and Charging alongside live ones.": "Aucun ZIP importé pour le moment. Les données importées apparaissent dans Trajets et Charge, avec celles enregistrées en direct.",
      "EVConduit auto-pull": "Récupération automatique EVConduit",
      "checked {when}": "vérifié {when}",
      "not checked yet": "pas encore vérifié",
      "Pull new export files automatically (every 6 h)": "Récupérer automatiquement les nouveaux exports (toutes les 6 h)",
      "API key saved — leave blank to keep it": "Clé API enregistrée — laissez vide pour la conserver",
      "EVConduit API key (evc_…)": "Clé API EVConduit (evc_…)",
      "Save": "Enregistrer",
      "Pull now": "Récupérer maintenant",
      "Remove key": "Supprimer la clé",
      "The key is from your EVConduit profile (the same key the EVConduit integration uses). Only the read-only {list} list is called; each ZIP is fetched through its short-lived signed URL. Files whose window is already recorded are skipped.": "La clé provient de votre profil EVConduit (la même que celle de l'intégration EVConduit). Seule la liste {list}, en lecture seule, est interrogée ; chaque ZIP est récupéré via son URL signée de courte durée. Les fichiers dont la période est déjà enregistrée sont ignorés.",
      "GPSLogger tracks": "Traces GPSLogger",
      "{n} mapped": "{n} sur la carte",
      "Positions for backfilled trips come from {path}. Pick the car's tracker:": "Les positions des trajets importés proviennent de {path}. Choisissez le traceur de la voiture :",
      "{n} fixes": {"one": "{n} position", "other": "{n} positions"},
      "Attach GPS tracks": "Associer les traces GPS",
      "No GPSLogger database found at {path}. Backfilled trips stay without a map.": "Aucune base GPSLogger trouvée dans {path}. Les trajets importés restent sans carte.",
      "Only export trips without a track are touched, and only inside the tracker's coverage. Live trips keep the car's own GPS.": "Seuls les trajets importés sans trace sont concernés, et uniquement sur la période couverte par le traceur. Les trajets enregistrés en direct conservent le GPS de la voiture.",
      "What backfill does not do": "Ce que l'import ne fait pas",
      "Only the period before local recording began is imported: rows that overlap live data are skipped, so a drive the car reported keeps its GPS track. The export has no coordinates of its own, so a backfilled trip has no map. Re-importing an overlapping window is idempotent.": "Seule la période antérieure au début de l'enregistrement local est importée : les données qui chevauchent le direct sont ignorées, un trajet transmis par la voiture conserve donc sa trace GPS. L'export ne contient pas de coordonnées, un trajet importé n'a donc pas de carte. Réimporter une période déjà couverte ne crée pas de doublons.",
      "Could not save EVConduit settings: {error}": "Impossible d'enregistrer les réglages EVConduit : {error}",
      "Remove the stored EVConduit API key and stop auto-pull?": "Supprimer la clé API EVConduit enregistrée et arrêter la récupération automatique ?",
      "Could not clear the key: {error}": "Impossible de supprimer la clé : {error}",
      "Enable auto-pull and save a key first.": "Activez d'abord la récupération automatique et enregistrez une clé.",
      "{downloaded} downloaded, {skipped} skipped, {checked} listed.": "Téléchargés : {downloaded}, ignorés : {skipped}, listés : {checked}.",
      "Error: {error}": "Erreur : {error}",
      "EVConduit pull failed: {error}": "Échec de la récupération EVConduit : {error}",
      "{n} trip(s) mapped, {without} without usable fixes.": "Trajets avec carte : {n}, sans position exploitable : {without}.",
      "{n} trip(s) mapped.": "Trajets avec carte : {n}.",
      "Could not attach GPS: {error}": "Impossible d'associer les traces GPS : {error}",
      "Could not change the tracker: {error}": "Impossible de changer de traceur : {error}",
      "Folder to watch for export ZIPs": "Dossier à surveiller pour les ZIP d'export",
      "Enter an absolute path.": "Saisissez un chemin absolu.",
      "Could not change the folder: {error}": "Impossible de changer de dossier : {error}",
      "Choose a ZIP first.": "Choisissez d'abord un ZIP.",
      "Upload failed: {error}": "Échec de l'envoi : {error}",
      "Scan failed: {error}": "Échec de l'analyse : {error}",
      "Lifetime distance": "Distance totale",
      "Lifetime charges": "Total des charges",
      "Lifetime trips": "Total des trajets",
      "Best efficiency": "Meilleure consommation",
      "Monthly": "Par mois",
      "last 12 months": "12 derniers mois",
      "Month": "Mois",
      "Charged": "Chargé",
      "A month appears once it has a trip or a charge.": "Un mois apparaît dès qu'il contient un trajet ou une charge.",
      "Could not load": "Chargement impossible",
      "← Back": "← Retour",
      "Trip": "Trajet",
      "Charge": "Charge",
      "Moving time": "Temps de conduite",
      "Route": "Itinéraire",
      "from GPSLogger": "d'après GPSLogger",
      "from recorded positions": "d'après les positions enregistrées",
      "no positions recorded": "aucune position enregistrée",
      "Started": "Début",
      "Ended": "Fin",
      "Max speed": "Vitesse max.",
      "Average speed": "Vitesse moyenne",
      "Pack temperature": "Température de la batterie",
      "Max acceleration": "Accélération max.",
      "Max braking": "Freinage max.",
      "Max lateral": "Accélération latérale max.",
      "Steering": "Angle du volant",
      "Energy is estimated from the state-of-charge change, not measured at the motor.": "L'énergie est estimée d'après la variation du niveau de batterie, et non mesurée au niveau du moteur.",
      "estimated": "estimée",
      "measured": "mesurée",
      "Duration": "Durée",
      "Peak power": "Puissance max.",
      "Power curve": "Courbe de puissance",
      "recorded samples": "relevés enregistrés",
      "saved total": "total saisi",
      "energy × the configured rate": "énergie × tarif configuré",
      "What this charge actually cost you — enter 0 for a free charge. Leave it empty and save to go back to the configured rate.": "Ce que cette charge vous a réellement coûté : saisissez 0 pour une charge gratuite. Laissez vide et enregistrez pour revenir au tarif configuré.",
      "Total paid": "Total payé",
      "Total paid for this charge": "Total payé pour cette charge",
      "Save cost": "Enregistrer le coût",
      "Use the rate": "Utiliser le tarif",
      "Average power": "Puissance moyenne",
      "Charger drew": "Fourni par la borne",
      "Coverage": "Couverture des données",
    },
  };

  let languageTag = "en";
  const language = () => languageTag.toLowerCase().split(/[-_]/)[0] || "en";

  // Dates and numbers follow the panel's language once it is translated;
  // otherwise they keep following the browser, as before.
  const locale = () => (I18N[language()] ? languageTag.replace("_", "-") : undefined);

  const t = (text, vars = {}) => {
    let out = I18N[language()]?.[text] ?? text;
    if (typeof out === "object") {
      out = out[new Intl.PluralRules(language()).select(Number(vars.n))] ?? out.other;
    }
    return out.replace(/\{(\w+)\}/g, (match, key) => (key in vars ? String(vars[key] ?? "") : match));
  };

  // The API writes these sentences in English. A translated panel rebuilds them
  // from the figures in the same payload; an untranslated one shows them as is.
  const serverLabel = (label) => {
    const cabin = /^Cabin (\d+) °C or hotter$/.exec(label || "");
    return cabin ? t("Cabin {n} °C or hotter", { n: cabin[1] }) : t(label || "");
  };

  const findingLines = (data) => {
    if (!I18N[language()]) return data.findings || [];
    const conditions = data.conditions || [];
    const lines = conditions
      .filter((row) => row.verdict === "higher" || row.verdict === "lower")
      .map((row) => t(row.verdict === "higher"
        ? "{label}: {delta} %/day more drain than when it is off ({on} h on vs {off} h off)."
        : "{label}: {delta} %/day less drain than when it is off ({on} h on vs {off} h off).", {
        label: serverLabel(row.label), delta: num(Math.abs(row.delta_pct_per_day), 2),
        on: num(row.on.hours, 1), off: num(row.off.hours, 1),
      }));
    return lines.length ? lines : (data.findings || []).map((line) => t(line));
  };

  const wakeNote = (data) => {
    const totals = data.totals || {};
    if (!I18N[language()] || !totals.wakes) return t(data.wake_note || "");
    const vars = {
      n: num(totals.wakes), hours: num(totals.wakes_hours, 1), asked: num(totals.wakes_integration),
    };
    return missing(totals.wakes_per_day)
      ? t("{n} wake-ups in {hours} parked hours; {asked} asked for by this integration.", vars)
      : t("{n} wake-ups in {hours} parked hours ({rate}/day); {asked} asked for by this integration.", {
        ...vars, rate: num(totals.wakes_per_day, 1),
      });
  };

  const num = (value, digits = 0) => {
    if (value === null || value === undefined || Number.isNaN(Number(value))) return "–";
    return Number(value).toLocaleString(locale(), {
      minimumFractionDigits: digits,
      maximumFractionDigits: digits,
    });
  };

  const duration = (seconds) => {
    const total = Math.max(0, Math.round(Number(seconds) || 0));
    const hours = Math.floor(total / 3600);
    const minutes = Math.round((total % 3600) / 60);
    if (hours && minutes) return t("{h}h {m}m", { h: hours, m: minutes });
    if (hours) return t("{h}h", { h: hours });
    return t("{m}m", { m: minutes });
  };

  const stamp = (epoch) => {
    if (!epoch) return "–";
    const date = new Date(epoch * 1000);
    return date.toLocaleString(locale(), {
      weekday: "short", day: "numeric", month: "short",
      hour: "2-digit", minute: "2-digit",
    });
  };

  const dayLabel = (iso) => {
    const date = new Date(`${iso}T00:00:00`);
    return date.toLocaleDateString(locale(), { day: "numeric", month: "short" });
  };

  const ago = (epoch) => {
    if (!epoch) return t("never");
    const seconds = Math.max(0, Math.round(Date.now() / 1000 - epoch));
    if (seconds < 90) return t("just now");
    if (seconds < 3600) return t("{n} min ago", { n: Math.round(seconds / 60) });
    if (seconds < 86400) return t("{n} h ago", { n: Math.round(seconds / 3600) });
    return t("{n} d ago", { n: Math.round(seconds / 86400) });
  };

  const missing = (value) => value === null || value === undefined;

  const money = (value, currency) =>
    value === null || value === undefined ? null : `${currency || ""} ${num(value, 2)}`.trim();

  /* ── charts ─────────────────────────────────────────────── */

  // The charts of the current render, by data-chart index: where each point sits,
  // and the text its tooltip shows. _bindCharts() reads them after the render.
  let charts = [];

  // The drawing is scaled to its card, text included: a phone gets a narrower
  // one so that the axis stays readable.
  const chartWidth = () => (window.innerWidth <= 600 ? 400 : 760);
  const PAD_LEFT = 58;
  const PAD_RIGHT = 16;

  // An axis from zero to a round value at or above max, in three to five steps.
  const niceScale = (max) => {
    const raw = (max > 0 ? max : 1) / 4;
    const magnitude = 10 ** Math.floor(Math.log10(raw));
    const factor = [1, 2, 2.5, 5, 10].find((value) => value * magnitude >= raw * 0.999);
    const step = factor * magnitude;
    const count = Math.max(1, Math.ceil((max > 0 ? max : 1) / step - 1e-9));
    const digits = Math.max(0, (factor === 2.5 ? 1 : 0) - Math.floor(Math.log10(magnitude) + 1e-9));
    return {
      top: step * count,
      digits,
      values: Array.from({ length: count + 1 }, (_, index) => index * step),
    };
  };

  const yAxis = (scale, y, width, label) => scale.values.map((value) => `
        <line x1="${PAD_LEFT}" y1="${y(value).toFixed(1)}" x2="${width - PAD_RIGHT}" y2="${y(value).toFixed(1)}" class="grid"/>
        <text x="${PAD_LEFT - 8}" y="${(y(value) + 4).toFixed(1)}" class="axis" text-anchor="end">${esc(num(value, scale.digits))} ${esc(label)}</text>`).join("");

  const dayAxis = (rows, x, height) => [0, Math.floor(rows.length / 2), rows.length - 1]
    .filter((value, index, list) => list.indexOf(value) === index)
    .map((index) => `<text x="${x(index).toFixed(1)}" y="${height - 4}" class="axis" text-anchor="${index === 0 ? "start" : index === rows.length - 1 ? "end" : "middle"}">${esc(dayLabel(rows[index].day))}</text>`)
    .join("");

  // Wraps a chart with its tooltip. `points` are [x, y] in drawing units, in
  // order of x; `tip(index)` returns the value and what it belongs to.
  const hoverable = (svg, { width, height, points, tip, bars = false }) => {
    charts.push({ width, height, points, tip });
    // The line also shows which day is meant when its bar is empty.
    const cursor = `
        <line class="cursor" y1="0" y2="${height - 20}" visibility="hidden"/>${bars ? "" : `
        <circle class="cursor-dot" r="4.5" visibility="hidden"/>`}`;
    return `
      <div class="chart-box" data-chart="${charts.length - 1}" tabindex="0">
        ${svg.replace("</svg>", `${cursor}</svg>`)}
        <div class="chart-tip" role="status" hidden><strong></strong><span></span></div>
      </div>`;
  };

  // What a day's tooltip says next to the value: the date, and how many trips or
  // charges make it up when the series counts them.
  const dayTip = (row, key, label) => {
    const parts = [dayLabel(row.day)];
    if (key === "distance_km" && row.trips) {
      parts.push(t(row.trips === 1 ? "{n} trip" : "{n} trips", { n: num(row.trips) }));
    }
    if (key === "charge_kwh" && row.charges) {
      parts.push(t(row.charges === 1 ? "{n} charge" : "{n} charges", { n: num(row.charges) }));
    }
    return [`${num(Number(row[key]) || 0, 1)} ${label}`, parts.join(" · ")];
  };

  function areaChart(rows, { height = 190, key = "distance_km", label = "km" } = {}) {
    if (!rows.length) return `<div class="empty">${t("No data in this period.")}</div>`;
    const width = chartWidth(), padTop = 10, padBottom = 24;
    const scale = niceScale(Math.max(...rows.map((row) => Number(row[key]) || 0)));
    const step = rows.length > 1 ? (width - PAD_LEFT - PAD_RIGHT) / (rows.length - 1) : 0;
    const x = (index) => PAD_LEFT + index * step;
    const y = (value) => height - padBottom - (value / scale.top) * (height - padTop - padBottom);
    const points = rows.map((row, index) => [x(index), y(Number(row[key]) || 0)]);
    const line = points.map((point, index) => `${index ? "L" : "M"}${point[0].toFixed(1)},${point[1].toFixed(1)}`).join(" ");
    const area = `${line} L${points[points.length - 1][0].toFixed(1)},${height - padBottom} L${PAD_LEFT},${height - padBottom} Z`;
    return hoverable(`
      <svg viewBox="0 0 ${width} ${height}" class="chart" role="img" aria-label="${esc(t("{label} over time", { label }))}">
        <defs>
          <linearGradient id="fill" x1="0" y1="0" x2="0" y2="1">
            <stop offset="0%" stop-color="var(--xc-primary)" stop-opacity=".28"/>
            <stop offset="100%" stop-color="var(--xc-primary)" stop-opacity="0"/>
          </linearGradient>
        </defs>
        ${yAxis(scale, y, width, label)}
        <path d="${area}" fill="url(#fill)"/>
        <path d="${line}" fill="none" stroke="var(--xc-primary)" stroke-width="2.2" stroke-linejoin="round" stroke-linecap="round"/>
        ${dayAxis(rows, x, height)}
      </svg>`, { width, height, points, tip: (index) => dayTip(rows[index], key, label) });
  }

  function barChart(rows, { height = 170, key = "charge_kwh", label = "kWh" } = {}) {
    if (!rows.length) return `<div class="empty">${t("No data in this period.")}</div>`;
    const width = chartWidth(), padTop = 10, padBottom = 24;
    const scale = niceScale(Math.max(...rows.map((row) => Number(row[key]) || 0)));
    const slot = (width - PAD_LEFT - PAD_RIGHT) / rows.length;
    const barWidth = Math.min(18, slot * 0.62);
    const x = (index) => PAD_LEFT + index * slot + slot / 2;
    const y = (value) => height - padBottom - (value / scale.top) * (height - padTop - padBottom);
    const points = rows.map((row, index) => [x(index), y(Number(row[key]) || 0)]);
    const bars = rows.map((row, index) => {
      const value = Number(row[key]) || 0;
      const barHeight = Math.max(height - padBottom - points[index][1], value > 0 ? 1.5 : 0);
      return `<rect x="${(points[index][0] - barWidth / 2).toFixed(1)}" y="${(height - padBottom - barHeight).toFixed(1)}" width="${barWidth.toFixed(1)}" height="${barHeight.toFixed(1)}" rx="2" class="bar"/>`;
    }).join("");
    return hoverable(`
      <svg viewBox="0 0 ${width} ${height}" class="chart" role="img" aria-label="${esc(t("{label} per day", { label }))}">
        ${yAxis(scale, y, width, label)}
        ${bars}
        ${dayAxis(rows, x, height)}
      </svg>`, { width, height, points, bars: true, tip: (index) => dayTip(rows[index], key, label) });
  }

  function trackMap(points) {
    if (!points || points.length < 1) {
      return `<div class="empty">${t("This trip has no GPS track. The car did not report a position while it was sampled.")}</div>`;
    }
    const width = 760, height = 320, pad = 22;
    const lats = points.map((point) => Number(point.lat));
    const lons = points.map((point) => Number(point.lon));
    const minLat = Math.min(...lats), maxLat = Math.max(...lats);
    const minLon = Math.min(...lons), maxLon = Math.max(...lons);
    // One uniform scale for both axes: stretching each to fill the box turns a
    // straight road into a diagonal and makes a short trip look like a detour.
    const midLat = (minLat + maxLat) / 2;
    const latSpan = Math.max(maxLat - minLat, 1e-5);
    const lonSpan = Math.max((maxLon - minLon) * Math.cos(midLat * Math.PI / 180), 1e-5);
    const scale = Math.min((width - pad * 2) / lonSpan, (height - pad * 2) / latSpan);
    const offsetX = (width - lonSpan * scale) / 2;
    const offsetY = (height - latSpan * scale) / 2;
    const cos = Math.cos(midLat * Math.PI / 180) || 1;
    const x = (lon) => offsetX + (lon - minLon) * cos * scale;
    const y = (lat) => height - offsetY - (lat - minLat) * scale;
    const path = points.map((point, index) => `${index ? "L" : "M"}${x(Number(point.lon)).toFixed(1)},${y(Number(point.lat)).toFixed(1)}`).join(" ");
    const first = points[0], last = points[points.length - 1];
    return `
      <svg viewBox="0 0 ${width} ${height}" class="chart map" role="img" aria-label="${esc(t("Trip route"))}">
        ${[0.2, 0.4, 0.6, 0.8].map((f) => `<line x1="${pad}" y1="${pad + f * (height - pad * 2)}" x2="${width - pad}" y2="${pad + f * (height - pad * 2)}" class="grid"/>`).join("")}
        <path d="${path}" fill="none" stroke="var(--xc-primary)" stroke-width="3" stroke-linejoin="round" stroke-linecap="round"/>
        <circle cx="${x(Number(first.lon)).toFixed(1)}" cy="${y(Number(first.lat)).toFixed(1)}" r="6" class="start"/>
        <circle cx="${x(Number(last.lon)).toFixed(1)}" cy="${y(Number(last.lat)).toFixed(1)}" r="6" class="end"/>
      </svg>
      <div class="map-legend"><span><i class="dot start"></i>${t("Start")}</span><span><i class="dot end"></i>${t("End")}</span><span class="muted">${t(points.length === 1 ? "{n} position" : "{n} positions", { n: points.length })}</span></div>`;
  }

  const clock = (epoch) => new Date(epoch * 1000).toLocaleTimeString(locale(), { hour: "2-digit", minute: "2-digit" });

  // Round local times inside [first, last], at most `limit` of them.
  const timeTicks = (first, last, limit) => {
    const minutes = [1, 2, 5, 10, 15, 30, 60, 120, 180, 240, 360, 720, 1440];
    const step = 60 * (minutes.find((value) => (last - first) / (value * 60) < limit) || 2880);
    const midnight = new Date(first * 1000).setHours(0, 0, 0, 0) / 1000;
    const ticks = [];
    for (let tick = midnight + Math.ceil((first - midnight) / step) * step; tick <= last; tick += step) ticks.push(tick);
    return ticks;
  };

  function lineChart(points, { height = 220, valueKey = "power_kw", label = "kW" } = {}) {
    const usable = (points || []).filter((point) =>
      point[valueKey] !== null && point[valueKey] !== undefined
      && Number.isFinite(Number(point[valueKey])));
    if (usable.length < 2) return `<div class="empty">${t("Not enough samples for a curve.")}</div>`;
    const width = chartWidth(), padTop = 10, padBottom = 24;
    const scale = niceScale(Math.max(...usable.map((point) => Number(point[valueKey]))));
    // Placed by time, not by rank: samples are not evenly spaced.
    const first = Number(usable[0].ts), last = Number(usable[usable.length - 1].ts);
    const x = (ts) => PAD_LEFT + ((ts - first) / Math.max(last - first, 1)) * (width - PAD_LEFT - PAD_RIGHT);
    const y = (value) => height - padBottom - (Math.max(value, 0) / scale.top) * (height - padTop - padBottom);
    const coords = usable.map((point) => [x(Number(point.ts)), y(Number(point[valueKey]))]);
    const line = coords.map((point, index) => `${index ? "L" : "M"}${point[0].toFixed(1)},${point[1].toFixed(1)}`).join(" ");
    const ticks = timeTicks(first, last, width < 600 ? 5 : 9).map((tick) =>
      `<text x="${x(tick).toFixed(1)}" y="${height - 4}" class="axis" text-anchor="middle">${esc(clock(tick))}</text>`).join("");
    return hoverable(`
      <svg viewBox="0 0 ${width} ${height}" class="chart" role="img" aria-label="${esc(t("{label} curve", { label }))}">
        ${yAxis(scale, y, width, label)}
        <path d="${line}" fill="none" stroke="var(--xc-primary)" stroke-width="2.2" stroke-linejoin="round"/>
        ${ticks}
      </svg>`, {
      width, height, points: coords,
      tip: (index) => {
        const point = usable[index];
        const soc = missing(point.soc) ? "" : ` · ${num(point.soc)}%`;
        return [`${num(point[valueKey], 1)} ${label}`, `${clock(Number(point.ts))}${soc}`];
      },
    });
  }

  /* ── small pieces ───────────────────────────────────────── */

  const kpi = (label, value, unit, note) => `
    <div class="kpi">
      <div class="kpi-label">${esc(label)}</div>
      <div class="kpi-value">${value}<span class="kpi-unit">${esc(unit || "")}</span></div>
      ${note ? `<div class="kpi-note">${esc(note)}</div>` : ""}
    </div>`;

  const badge = (text, tone = "") => `<span class="badge ${tone}">${esc(text)}</span>`;

  const tripRow = (trip) => `
    <button class="row" data-kind="trip" data-id="${esc(trip.id)}">
      <div class="row-main">
        <div class="row-title">${esc(stamp(trip.started_at))}</div>
        <div class="row-sub">${esc(num(trip.distance_km, 1))} km · ${esc(t("{duration} moving", { duration: duration(trip.moving_s) }))}${trip.max_speed_kmh ? ` · ${esc(num(trip.max_speed_kmh))} km/h max` : ""}</div>
      </div>
      <div class="row-side">
        <div class="row-value">${trip.consumption_kwh_100km !== null ? `${esc(num(trip.consumption_kwh_100km, 1))} <small>kWh/100km</small>` : "–"}</div>
        <div class="row-sub">${trip.soc_start !== null && trip.soc_end !== null ? `${esc(num(trip.soc_start))}% → ${esc(num(trip.soc_end))}%` : ""}</div>
      </div>
    </button>`;

  const chargeRow = (charge) => `
    <button class="row" data-kind="charge" data-id="${esc(charge.id)}">
      <div class="row-main">
        <div class="row-title">${esc(stamp(charge.started_at))} ${charge.is_dc ? badge("DC", "dc") : badge("AC", "ac")}${charge.estimated ? badge(t("est."), "muted") : ""}</div>
        <div class="row-sub">${esc(num(charge.energy_kwh, 1))} kWh · ${esc(duration(charge.duration_s))}${charge.peak_power_kw ? ` · ${esc(num(charge.peak_power_kw, 1))} ${t("kW peak")}` : ""}</div>
      </div>
      <div class="row-side">
        <div class="row-value">${charge.cost !== null ? esc(money(charge.cost, charge.currency)) : `${esc(num(charge.energy_kwh, 1))} <small>kWh</small>`}</div>
        <div class="row-sub">${charge.soc_start !== null && charge.soc_end !== null ? `${esc(num(charge.soc_start))}% → ${esc(num(charge.soc_end))}%` : ""}</div>
      </div>
    </button>`;

  /* ── the panel ──────────────────────────────────────────── */

  class XpengCardataPanel extends HTMLElement {
    constructor() {
      super();
      this.attachShadow({ mode: "open" });
      this._hass = null;
      this._meta = null;
      this._tab = "overview";
      this._days = 30;
      this._cache = {};
      this._detail = null;
      this._loading = false;
      this._error = null;
    }

    set hass(hass) {
      const first = !this._hass;
      this._hass = hass;
      const tag = String(hass?.locale?.language || hass?.language || "en");
      const changed = tag !== languageTag;
      languageTag = tag;
      if (first) this._boot();
      else if (changed && this._meta) this._render();
    }

    connectedCallback() {
      if (this._hass) this._boot();
    }

    async _boot() {
      if (this._booted) return;
      this._booted = true;
      await this._loadMeta();
      await this._load();
    }

    async _api(path, params = {}) {
      const query = new URLSearchParams();
      Object.entries(params).forEach(([key, value]) => {
        if (value !== null && value !== undefined && value !== "") query.set(key, value);
      });
      const suffix = query.toString() ? `?${query}` : "";
      return this._hass.callApi("GET", `${ENDPOINT}${path}${suffix}`);
    }

    async _loadMeta() {
      try {
        this._meta = await this._api("/meta");
      } catch (err) {
        this._meta = { enabled: false, error: String(err) };
      }
    }

    async _load(force = false) {
      if (!this._meta || this._meta.enabled === false) {
        this._render();
        return;
      }
      const key = `${this._tab}:${this._days}`;
      if (!force && this._cache[key]) {
        this._render();
        return;
      }
      this._loading = true;
      this._error = null;
      this._render();
      try {
        this._cache[key] = await this._api(this._path(), this._query());
      } catch (err) {
        this._error = err?.message || String(err);
      } finally {
        this._loading = false;
        this._render();
      }
    }

    _path() {
      return {
        overview: "/overview", trips: "/trips", charging: "/charging",
        battery: "/battery", parked: "/parked", reports: "/report", import: "/import",
      }[this._tab] || "/overview";
    }

    _query() {
      const days = this._days === 0 ? 3650 : this._days;
      if (this._tab === "overview") return { days };
      if (this._tab === "trips") return { days: Math.max(days, 90) };
      if (this._tab === "charging") return { days: Math.max(days, 90) };
      if (this._tab === "battery") return { days: Math.max(days, 90) };
      if (this._tab === "parked") return { days: Math.max(days, 90) };
      if (this._tab === "import") return {};
      return { days: Math.max(days, 365) };
    }

    _data() {
      return this._cache[`${this._tab}:${this._days}`];
    }

    _selectTab(tab) {
      if (this._tab === tab) return;
      this._tab = tab;
      this._detail = null;
      this._load();
    }

    _setDays(days) {
      this._days = days;
      this._detail = null;
      this._load(true);
    }

    async _disableRecording() {
      if (!window.confirm(t("Stop recording new trips and samples? Existing data is kept."))) return;
      try {
        await this._hass.callApi("POST", `${ENDPOINT}/settings`, { enabled: false });
        this._cache = {};
        await this._loadMeta();
        await this._load(true);
      } catch (err) {
        window.alert(t("Could not stop recording: {error}", { error: err?.message || err }));
      }
    }

    async _enableRecording() {
      try {
        await this._hass.callApi("POST", `${ENDPOINT}/settings`, { enabled: true });
        this._cache = {};
        await this._loadMeta();
        await this._load(true);
      } catch (err) {
        window.alert(t("Could not enable recording: {error}", { error: err?.message || err }));
      }
    }

    async _promptRate() {
      const current = this._meta?.rate;
      const answer = window.prompt(
        t("Energy rate per kWh (e.g. 0.32). Leave blank to hide cost figures."),
        current === null || current === undefined ? "" : String(current),
      );
      if (answer === null) return;
      const rate = answer.trim() === "" ? 0 : Number(answer);
      if (!Number.isFinite(rate) || rate < 0 || rate > 10) {
        window.alert(t("Enter a rate between 0 and 10 per kWh."));
        return;
      }
      try {
        await this._hass.callApi("POST", `${ENDPOINT}/settings`, { rate });
        this._cache = {};
        await this._loadMeta();
        await this._load(true);
      } catch (err) {
        window.alert(t("Could not save the rate: {error}", { error: err?.message || err }));
      }
    }

    async _saveChargeCost(clear = false) {
      const detail = this._detail;
      if (!detail || detail.kind !== "charge") return;
      let cost = null;
      if (!clear) {
        const raw = this.shadowRoot.querySelector("[data-charge-cost]")?.value ?? "";
        if (raw.trim() !== "") {
          cost = Number(raw);
          if (!Number.isFinite(cost) || cost < 0 || cost > 100000) {
            window.alert(t("Enter the total paid (0 for free), or leave it empty to use the rate."));
            return;
          }
        }
      }
      try {
        await this._hass.callApi("POST", `${ENDPOINT}/charge_cost`, { id: detail.id, cost });
        this._cache = {};
        await this._openDetail("charge", detail.id);
      } catch (err) {
        window.alert(t("Could not save the cost: {error}", { error: err?.message || err }));
      }
    }

    async _openDetail(kind, id) {
      const key = `${kind}:${id}`;
      this._detail = { kind, id, data: this._cache[key] || null, loading: true };
      this._render();
      try {
        const data = await this._api(kind === "trip" ? "/trips" : "/charging", { id });
        this._detail.data = data;
        this._cache[key] = data;
      } catch (err) {
        this._detail.error = err?.message || String(err);
      } finally {
        this._detail.loading = false;
        this._render();
      }
    }

    /* ── render ── */

    _render() {
      if (this._map) {
        try { this._map.remove(); } catch (err) { /* already detached */ }
        this._map = null;
      }
      charts = [];
      const meta = this._meta || {};
      const body = !meta.enabled ? this._disabled()
        : this._detail ? this._detailView()
          : this._tabView();
      this.shadowRoot.innerHTML = `
        <style>${STYLE}</style>
        <div class="wrap">
          ${this._header()}
          ${meta.enabled === false ? "" : this._tabs()}
          ${this._error ? `<div class="error">${esc(this._error)}</div>` : ""}
          ${this._loading ? `<div class="loading"><span class="spinner"></span>${t("Reading the local store…")}</div>` : body}
          <footer>${t("Local data · recorded by xpengtk")}${meta.version ? ` v${esc(meta.version)}` : ""}${meta.recorder?.samples !== undefined ? ` · ${t("{n} samples", { n: num(meta.recorder.samples) })}` : ""}</footer>
        </div>`;
      this._bind();
      this._renderMap();
    }

    _header() {
      const meta = this._meta || {};
      const vehicle = meta.vehicle || {};
      const live = this._data()?.live || meta.recorder?.live || {};
      const title = vehicle.name || "XPENG Data";
      const tail = vehicle.vin ? `…${String(vehicle.vin).slice(-6)}` : "";
      const state = live.available
        ? `${num(live.soc)}% · ${num(live.range_km)} km${live.charging ? ` · ${t("charging")}` : ""}`
        : t("no live reading yet");
      return `
        <header>
          <div>
            <h1>${esc(title)}</h1>
            <p class="muted">${esc(tail)} · ${esc(state)}</p>
          </div>
          <div class="header-actions">
            ${[7, 30, 90, 0].map((days) => `<button class="chip ${days === this._days ? "on" : ""}" data-days="${days}">${days === 0 ? t("All") : t("{n}d", { n: days })}</button>`).join("")}
            <button class="icon" data-refresh title="${esc(t("Refresh"))}">↻</button>
          </div>
        </header>`;
    }

    _tabs() {
      return `<nav class="tabs">${TABS.map(([id, label]) =>
        `<button class="tab ${id === this._tab && !this._detail ? "on" : ""}" data-tab="${id}">${esc(t(label))}</button>`
      ).join("")}</nav>`;
    }

    _disabled() {
      return `<div class="card empty-state">
        <h2>${t("Local recording is off")}</h2>
        <p>${t("The car entities still work. Turning recording on builds trips, charges and reports from the telemetry Home Assistant already receives. Data stays in this Home Assistant instance.")}</p>
        <button class="chip on" data-enable>${t("Turn on local recording")}</button>
        ${this._meta?.error ? `<p class="muted">${esc(this._meta.error)}</p>` : ""}
      </div>`;
    }

    _tabView() {
      const data = this._data();
      if (!data) return `<div class="card skeleton">${t("Loading…")}</div>`;
      if (this._tab === "overview") return this._overview(data);
      if (this._tab === "trips") return this._trips(data);
      if (this._tab === "charging") return this._charging(data);
      if (this._tab === "battery") return this._battery(data);
      if (this._tab === "parked") return this._parked(data);
      if (this._tab === "import") return this._import(data);
      return this._reports(data);
    }

    _overview(data) {
      const kpis = data.kpis || {};
      const live = data.live || {};
      const series = data.series || [];
      return `
        <section class="kpis">
          ${kpi(t("Distance"), num(kpis.distance_km, 0), "km", t("{n} trips", { n: num(kpis.trips) }))}
          ${kpi(t("Energy charged"), num(kpis.charge_kwh, 0), "kWh", t("{n} charges", { n: num(kpis.charges) }))}
          ${kpi(t("Efficiency"), kpis.consumption_kwh_100km === null ? "–" : num(kpis.consumption_kwh_100km, 1), "kWh/100km", t("from trips with energy"))}
          <div class="kpi">
            <div class="kpi-label">${t("Cost")}</div>
            <div class="kpi-value">${kpis.cost === null ? "–" : num(kpis.cost, 2)}<span class="kpi-unit">${esc(kpis.currency || "")}</span></div>
            <div class="kpi-note">${kpis.cost === null
              ? (kpis.cost_mixed
                ? t("costs in more than one currency")
                : `<button class="link" data-set-rate>${t("Set an energy rate")}</button>`)
              : (kpis.cost_unpriced
                ? t("{n} charges without a price", { n: num(kpis.cost_unpriced) })
                : (kpis.cost_estimated
                  ? t("includes rate-based estimates on {n} kWh", { n: num(kpis.cost_estimated_kwh, 1) })
                  : t("saved charge totals or the rate")))}</div>
          </div>
        </section>

        ${live.available ? `<section class="live card">
          <div class="live-item"><span class="live-label">${t("Battery")}</span><strong>${num(live.soc)}%</strong></div>
          <div class="live-item"><span class="live-label">${t("Range")}</span><strong>${num(live.range_km)} km</strong></div>
          <div class="live-item"><span class="live-label">${t("Odometer")}</span><strong>${num(live.odometer_km)} km</strong></div>
          <div class="live-item"><span class="live-label">${live.charging ? t("Charging at") : t("Last update")}</span><strong>${live.charging ? `${num(live.power_kw, 1)} kW` : esc(ago(live.ts))}</strong></div>
        </section>` : ""}

        <section class="card">
          <div class="card-head"><h2>${t("Distance")}</h2><span class="muted">${(data.period?.days || 0) >= 3650 ? t("all recorded time") : t("last {n} days", { n: num(data.period?.days || 0) })}</span></div>
          ${areaChart(series, { key: "distance_km", label: "km" })}
        </section>
        <section class="card">
          <div class="card-head"><h2>${t("Energy charged")}</h2><span class="muted">${t("kWh per day")}</span></div>
          ${barChart(series, { key: "charge_kwh", label: "kWh" })}
        </section>

        <div class="grid-2">
          <section class="card">
            <div class="card-head"><h2>${t("Recent trips")}</h2><button class="link" data-tab="trips">${t("All trips →")}</button></div>
            ${(data.recent_trips || []).length ? data.recent_trips.map(tripRow).join("") : `<div class="empty">${t("No trips recorded yet.")}</div>`}
          </section>
          <section class="card">
            <div class="card-head"><h2>${t("Recent charges")}</h2><button class="link" data-tab="charging">${t("All charges →")}</button></div>
            ${(data.recent_charges || []).length ? data.recent_charges.map(chargeRow).join("") : `<div class="empty">${t("No charges recorded yet.")}</div>`}
          </section>
        </div>

        <section class="card highlights">
          <div class="card-head"><h2>${t("Highlights")}</h2></div>
          <div class="highlight-grid">
            ${this._highlight(t("Longest trip"), data.highlights?.longest_trip, (item) => `${num(item.distance_km, 1)} km`)}
            ${this._highlight(t("Biggest charge"), data.highlights?.biggest_charge, (item) => `${num(item.energy_kwh, 1)} kWh`)}
            ${this._highlight(t("Fastest charge"), data.highlights?.fastest_charge, (item) => `${num(item.peak_power_kw, 1)} kW`)}
          </div>
        </section>`;
    }

    _highlight(label, item, value) {
      if (!item) return `<div class="highlight"><span>${esc(label)}</span><strong>–</strong></div>`;
      return `<div class="highlight"><span>${esc(label)}</span><strong>${esc(value(item))}</strong><small>${esc(stamp(item.started_at))}</small></div>`;
    }

    _trips(data) {
      const trips = data.trips || [];
      const totals = data.totals || {};
      return `
        <section class="kpis small">
          ${kpi(t("Trips"), num(totals.trips), "", data.period?.from + " – " + data.period?.to)}
          ${kpi(t("Distance"), num(totals.distance_km, 0), "km")}
          ${kpi(t("Energy"), num(totals.energy_kwh, 1), "kWh")}
          ${kpi(t("Efficiency"), totals.consumption_kwh_100km === null ? "–" : num(totals.consumption_kwh_100km, 1), "kWh/100km")}
        </section>
        <section class="card">
          <div class="card-head"><h2>${t("Trip log")}</h2><span class="muted">${t("{n} recorded", { n: trips.length })}</span></div>
          ${trips.length ? trips.map(tripRow).join("") : `<div class="empty">${t("No trips yet. Recording starts from now; a drive appears here after it ends.")}</div>`}
        </section>`;
    }

    _charging(data) {
      const charges = data.charges || [];
      const totals = data.totals || {};
      return `
        <section class="kpis small">
          ${kpi(t("Charges"), num(totals.charges), "", `${num(totals.ac)} AC · ${num(totals.dc)} DC`)}
          ${kpi(t("Energy"), num(totals.energy_kwh, 0), "kWh")}
          ${kpi(t("Cost"), totals.cost === null ? "–" : num(totals.cost, 2), totals.cost === null ? "" : (data.currency || ""), totals.cost_mixed ? t("costs in more than one currency") : (totals.cost_unpriced ? t("{n} charges without a price", { n: num(totals.cost_unpriced) }) : (data.rate ? t("saved totals or {rate}/kWh", { rate: num(data.rate, 3) }) : t("saved totals, or set a rate"))))}
        </section>
        <section class="card">
          <div class="card-head"><h2>${t("Charging sessions")}</h2><span class="muted">${t("{n} recorded", { n: charges.length })}</span></div>
          ${charges.length ? charges.map(chargeRow).join("") : `<div class="empty">${t("No charges yet. A session is recorded when the car reports charging power or state.")}</div>`}
        </section>`;
    }

    _battery(data) {
      const live = data.live || {};
      const soc = data.soc || {};
      const histogram = soc.start_histogram || [];
      const maxBucket = Math.max(...histogram, 1);
      return `
        <div class="grid-2">
          <section class="card">
            <div class="card-head"><h2>${t("Right now")}</h2></div>
            <div class="battery-now">
              <div class="ring" style="--pct:${Math.max(0, Math.min(100, Number(live.soc) || 0))}">
                <span>${num(live.soc)}%</span>
              </div>
              <div class="battery-stats">
                <div><span>${t("Range")}</span><strong>${num(live.range_km)} km</strong></div>
                <div><span>${t("Odometer")}</span><strong>${num(live.odometer_km)} km</strong></div>
                <div><span>${live.charging ? t("Charging") : t("Plugged in")}</span><strong>${live.charging ? `${num(live.power_kw, 1)} kW` : live.plugged ? t("yes") : t("no")}</strong></div>
                <div><span>${t("Updated")}</span><strong>${esc(ago(live.ts))}</strong></div>
              </div>
            </div>
          </section>
          <section class="card">
            <div class="card-head"><h2>${t("Tyres")}</h2><span class="muted">${data.archive_tyres ? t("from the last export") : "kPa"}</span></div>
            <div class="tyres">
              ${[t("Front left"), t("Front right"), t("Rear left"), t("Rear right")].map((label, index) => {
                const values = (live.tyres_kpa || []).some((value) => value !== null)
                  ? live.tyres_kpa
                  : (data.archive_tyres?.tyres_kpa || []);
                return `<div class="tyre"><span>${esc(label)}</span><strong>${num(values[index])}</strong></div>`;
              }).join("")}
            </div>
            <p class="muted small-note">${esc(t(data.note || ""))}</p>
          </section>
        </div>

        <div class="grid-2">
          <section class="card">
            <div class="card-head"><h2>${t("Charging habits")}</h2><span class="muted">${t("SoC at plug-in")}</span></div>
            <div class="histogram">
              ${histogram.map((count, index) => `
                <div class="hist-col">
                  <div class="hist-bar" style="height:${Math.max(3, Math.round(count / maxBucket * 100))}%"></div>
                  <span>${index * 10}%</span>
                </div>`).join("")}
            </div>
            <div class="pairs">
              <div><span>${t("Average start")}</span><strong>${soc.charge_start_avg === null ? "–" : num(soc.charge_start_avg) + "%"}</strong></div>
              <div><span>${t("Average finish")}</span><strong>${soc.charge_end_avg === null ? "–" : num(soc.charge_end_avg) + "%"}</strong></div>
              <div><span>${t("Sessions")}</span><strong>${num(data.charges?.total)}</strong></div>
            </div>
          </section>
          <section class="card">
            <div class="card-head"><h2>${t("Charge mix")}</h2></div>
            <div class="pairs">
              <div><span>${t("AC sessions")}</span><strong>${num(data.charges?.ac)}</strong></div>
              <div><span>${t("DC sessions")}</span><strong>${num(data.charges?.dc)}</strong></div>
              <div><span>${t("Usable pack")}</span><strong>${data.usable_kwh ? `${num(data.usable_kwh, 1)} kWh` : t("not set")}</strong></div>
              <div><span>${t("Measured capacity")}</span><strong>${data.capacity_estimate ? `${num(data.capacity_estimate, 1)} kWh` : "–"}</strong></div>
              <div><span>${t("Pack voltage")}</span><strong>${data.pack_voltage ? `${num(data.pack_voltage.min)}–${num(data.pack_voltage.max)} V` : "–"}</strong></div>
            </div>
          </section>
        </div>`;
    }

    _parked(data) {
      const totals = data.totals || {};
      const live = data.live || {};
      const series = data.daily || [];
      const conditions = data.conditions || [];
      const combinations = data.combinations || [];
      const episodes = data.episodes || [];
      const signals = data.signals || {};
      const wakeTracking = data.wake_tracking || {};
      const useKwh = Boolean(data.vehicle && data.vehicle.usable_kwh);
      const wakesKnown = Boolean(wakeTracking.recorded);
      const flag = (value) => value === null || value === undefined
        ? `<strong class="flag-unknown">${t("not reported")}</strong>`
        : `<strong class="${Number(value) > 0 ? "flag-on" : "flag-off"}">${Number(value) > 0 ? t("on") : t("off")}</strong>`;
      const verdictBadge = (verdict) => {
        if (verdict === "higher") return badge(t("higher"), "dc");
        if (verdict === "lower") return badge(t("lower"), "ac");
        if (verdict === "similar") return badge(t("no clear difference"), "muted");
        return badge(t("not enough data"), "muted");
      };
      return `
        <section class="kpis">
          ${kpi(t("Drain while parked"), num(totals.drain_pct, 1), "%", t("{n} kWh estimated", { n: num(totals.drain_kwh, 1) }))}
          ${kpi(t("Rate"), num(totals.rate_pct_per_day, 2), t("%/day"), totals.rate_kwh_per_day === null ? "" : `${num(totals.rate_kwh_per_day, 2)} ${t("kWh/day")}`)}
          ${kpi(t("Parked time"), duration((totals.hours || 0) * 3600), "", t("{n} sessions", { n: num(totals.episodes) }))}
          ${kpi(t("Cost"), missing(totals.cost) ? "–" : num(totals.cost, 2), data.currency || "", missing(totals.cost) ? t("set an energy rate to price it") : t("at the configured rate"))}
          ${kpi(t("Wakes"), wakesKnown ? num(totals.wakes) : "–", "", wakesKnown ? t("{rate}/day · {n} by this integration", { rate: num(totals.wakes_per_day, 1), n: num(totals.wakes_integration) }) : t("not recorded yet"))}
        </section>

        ${live.available ? `<section class="card">
          <div class="card-head"><h2>${live.parked ? t("Parked now") : t("Last reading")}</h2>
            <span class="muted">${live.parked && live.parked_since ? `${esc(t("since {date}", { date: stamp(live.parked_since) }))} · ${esc(duration(live.parked_seconds))}` : esc(ago(live.ts))}</span></div>
          <div class="pairs wide">
            <div><span>${t("Battery")}</span><strong>${num(live.soc)}%</strong></div>
            <div><span>${t("Range")}</span><strong>${num(live.range_km)} km</strong></div>
            <div><span>${t("Drained this park")}</span><strong>${missing(live.parked_drain_pct) ? "–" : `${num(live.parked_drain_pct, 1)}%`}</strong></div>
            <div><span>${t("Wakes this park")}</span><strong>${missing(live.wakes) ? "–" : num(live.wakes)}</strong></div>
            <div><span>X-Guard</span>${flag(live.xguard)}</div>
            <div><span>${t("12 V socket")}</span>${flag(live.trunk_power)}</div>
            <div><span>${t("A/C or heating")}</span>${flag(live.hvac)}</div>
            <div><span>${t("Cabin")}</span><strong>${missing(live.cabin_c) ? "–" : `${num(live.cabin_c, 1)} °C`}</strong></div>
            <div><span>${t("Battery preheating")}</span>${flag(live.keep_warm)}</div>
          </div>
        </section>` : ""}

        <section class="card">
          <div class="card-head"><h2>${t("Drain per day")}</h2><span class="muted">${useKwh ? t("kWh lost while parked") : t("% lost while parked")}</span></div>
          ${barChart(series, useKwh ? { key: "drain_kwh", label: "kWh" } : { key: "drain_pct", label: "%" })}
        </section>

        <section class="card">
          <div class="card-head"><h2>${t("Likely causes")}</h2><span class="muted">${conditions.length && conditions.some((c) => c.verdict !== "insufficient") ? t("what separates the sessions") : t("no comparison possible yet")}</span></div>
          ${(data.findings || []).length
            ? `<ul class="findings">${findingLines(data).map((line) => `<li>${esc(line)}</li>`).join("")}</ul>`
            : `<div class="empty">${t("No park sessions long enough to compare yet.")}</div>`}
          ${conditions.length ? `<table class="months">
            <thead><tr><th>${t("Condition")}</th><th>${t("On %/day")}</th><th>${t("Off %/day")}</th><th>${t("Difference")}</th><th>${t("Sessions")}</th></tr></thead>
            <tbody>${conditions.map((row) => `<tr>
              <td>${esc(serverLabel(row.label))} ${verdictBadge(row.verdict)}</td>
              <td>${missing(row.on.rate_pct_per_day) ? "–" : num(row.on.rate_pct_per_day, 2)}</td>
              <td>${missing(row.off.rate_pct_per_day) ? "–" : num(row.off.rate_pct_per_day, 2)}</td>
              <td>${missing(row.delta_pct_per_day) ? "–" : `${row.delta_pct_per_day > 0 ? "+" : ""}${num(row.delta_pct_per_day, 2)}`}</td>
              <td>${t("{on} on · {off} off", { on: num(row.on.episodes), off: num(row.off.episodes) })}</td>
            </tr>`).join("")}</tbody>
          </table>` : ""}
          <p class="muted small-note">${esc(t(data.note || ""))}</p>
        </section>

        ${combinations.length ? `<section class="card">
          <div class="card-head"><h2>${t("X-Guard and the 12 V socket")}</h2><span class="muted">${t("sessions of 4 h or more")}</span></div>
          <table class="months">
            <thead><tr><th>${t("Both were…")}</th><th>${t("Sessions")}</th><th>${t("Hours")}</th><th>${t("Drain")}</th><th>${t("Rate")}</th></tr></thead>
            <tbody>${combinations.map((row) => `<tr>
              <td>${esc(serverLabel(row.label))}</td>
              <td>${num(row.episodes)}</td>
              <td>${num(row.hours, 1)}</td>
              <td>${num(row.drain_kwh, 2)} kWh</td>
              <td>${missing(row.rate_pct_per_day) ? "–" : `${num(row.rate_pct_per_day, 2)} ${t("%/day")}`}</td>
            </tr>`).join("")}</tbody>
          </table>
        </section>` : ""}

        <section class="card">
          <div class="card-head"><h2>${t("Park sessions")}</h2><span class="muted">${t("{n} recorded", { n: episodes.length })}${totals.excluded ? ` · ${t("{n} excluded as likely drives", { n: num(totals.excluded) })}` : ""}</span></div>
          ${episodes.length
            ? [...episodes].reverse().map((episode) => this._parkedRow(episode, wakeTracking.since)).join("")
            : `<div class="empty">${t("No park session yet. A car left standing for half an hour appears here.")}</div>`}
          <p class="muted small-note">${t("Drain is the charge the car reported at the end minus the start of a park; XPENG reports whole percent, so it is an estimate. A session whose rate is too fast to be standby drain is shown but left out of the totals.")}</p>
        </section>

        <section class="card">
          <div class="card-head"><h2>${t("Cause signals")}</h2></div>
          ${signals.recorded
            ? `<p class="muted">${t("X-Guard, the 12 V socket, climate and battery preheating are recorded from {date}. Sessions before that show drain only.", { date: `<strong>${esc(stamp(signals.since))}</strong>` })}</p>`
            : `<p class="muted">${t("No cause signal has been recorded yet — only drain. This build stores X-Guard, the 12 V socket, climate and battery preheating from the next sample onward.")}</p>`}
          <p class="muted small-note">${esc(wakeNote(data))} ${t("A wake is a full state after at least ten minutes without one, so the same event is counted once however long the car stays awake. A wake caused by a force-upload from this integration is counted as such; a wake caused by a key or phone left close enough to keep the car awake looks the same as one caused by the app.")}</p>
        </section>`;
    }

    _parkedRow(episode, wakesSince) {
      const untracked = Boolean(wakesSince) && Number(episode.started_at || 0) < Number(wakesSince);
      const flags = episode.flags || {};
      const on = (key) => Number((flags[key] || {}).on_share) >= 0.5;
      const tags = [];
      if (on("xguard")) tags.push(badge("X-Guard", "warn"));
      if (on("trunk_power")) tags.push(badge("12 V", "warn"));
      if (on("hvac")) {
        tags.push(badge(
          episode.hvac_kind === "cool" ? t("A/C") : episode.hvac_kind === "heat" ? t("Heating") : t("Climate"),
          "warn",
        ));
      }
      if (on("keep_warm")) tags.push(badge(t("preheat"), "warn"));
      if (episode.ongoing) tags.push(badge(t("now"), "ac"));
      if (episode.grade === "short") tags.push(badge(t("short"), "muted"));
      if (!episode.plausible) tags.push(badge(t("likely a drive"), "muted"));
      return `
        <div class="row parked-row">
          <div class="row-main">
            <div class="row-title">${esc(stamp(episode.started_at))} · ${esc(duration(episode.seconds))} ${tags.join("")}</div>
            <div class="row-sub">${missing(episode.soc_start) ? "" : `${esc(num(episode.soc_start))}% → ${esc(num(episode.soc_end))}%`}${missing(episode.drain_kwh) ? "" : ` · ${esc(num(episode.drain_kwh, 2))} kWh`}${episode.wakes ? ` · ${esc(t(episode.wakes === 1 ? "{n} wake" : "{n} wakes", { n: num(episode.wakes) }))}` : untracked ? ` · ${t("wakes not recorded")}` : ""}${missing(episode.cabin_max_c) ? "" : ` · ${esc(t("cabin max {n} °C", { n: num(episode.cabin_max_c, 1) }))}`}</div>
          </div>
          <div class="row-side">
            <div class="row-value">${num(episode.rate_pct_per_day, 2)} <small>${t("%/day")}</small></div>
            <div class="row-sub">${missing(episode.rate_kwh_per_day) ? "" : `${esc(num(episode.rate_kwh_per_day, 2))} ${t("kWh/day")}`}</div>
          </div>
        </div>`;
    }

    _import(data) {
      if (!data || data.enabled === false) {
        return `<div class="card empty-state"><h2>${t("Backfill is unavailable")}</h2>
          <p>${t("Turn local recording on first; the importer shares its database.")}</p></div>`;
      }
      const history = data.history || [];
      const busy = data.status === "parsing";
      return `
        <section class="card recording-row">
          <div>
            <h2>${t("Local recording is on")}</h2>
            <p class="muted small-note">${t("Every trip, charge and sample below is being written to {path}. Turning it off keeps everything already recorded and leaves the car entities alone.", { path: "<code>/config/xpeng-cardata/</code>" })}</p>
          </div>
          <button class="chip" data-disable>${t("Turn off recording")}</button>
        </section>

        <section class="card import-note">
          <h2>${t("Get the export from XPENG")}</h2>
          <p>${t("Request it at {site} signed in as the <strong>vehicle owner's account</strong> — not the shared account this integration uses. XPENG emails a download link; save the ZIP and put it below. No XPENG login is needed here.", { site: "<code>xpeng.com/data-act</code>" })}</p>
        </section>

        <div class="grid-2">
          <section class="card">
            <div class="card-head"><h2>${t("Upload a ZIP")}</h2><span class="muted">${t("max 250 MB")}</span></div>
            <input type="file" accept=".zip,application/zip" class="file">
            <button class="chip on upload" data-upload>${t("Upload and import")}</button>
            <p class="muted small-note">${t("The file is kept in the watched folder under {folder} after parsing.", { folder: "<code>imported/</code>" })}</p>
          </section>

          <section class="card">
            <div class="card-head"><h2>${t("Watched folder")}</h2><span class="muted">${busy ? esc(t("importing {file}…", { file: data.current || "…" })) : t("{n} waiting", { n: num(data.pending) })}</span></div>
            <code class="path">${esc(data.directory || "")}</code>
            <button class="chip" data-scan>${t("Scan now")}</button>
            <button class="link" data-edit-folder>${t("Change folder")}</button>
            <p class="muted small-note">${t("Sync your Google Drive archive into this folder (for example {command}) and the next scan imports it.", {
              command: `<code>rclone copy "gdrive:XPENG Data" ${esc(data.directory || "/share/xpeng-data")} --include "*.zip"</code>`,
            })}</p>
          </section>
        </div>

        <section class="card">
          <div class="card-head"><h2>${t("Imported")}</h2><span class="muted">${t("{files} files · {trips} trips · {charges} charges · {rows} archive rows", {
            files: num(data.imports ?? history.length), trips: num(data.imported_trips),
            charges: num(data.imported_charges), rows: num(data.archive_samples),
          })}</span></div>
          ${data.last_error ? `<div class="error">${esc(data.last_error)}</div>` : ""}
          ${history.length ? `<table class="months imports">
            <thead><tr><th>${t("File")}</th><th>${t("When")}</th><th>${t("Trips")}</th><th>${t("Charges")}</th><th>${t("Archive")}</th><th>${t("Skipped")}</th><th>${t("Seconds")}</th></tr></thead>
            <tbody>${history.map((row) => `<tr>
              <td class="file-cell">${esc(row.filename)}${row.error ? ` <span class="badge dc">${t("failed")}</span>` : ""}</td>
              <td>${esc(stamp(row.imported_at))}</td>
              <td>${num(row.trips)}</td>
              <td>${num(row.charges)}</td>
              <td>${num(row.archive)}</td>
              <td>${num(row.skipped)}</td>
              <td>${num(row.seconds, 1)}</td>
            </tr>`).join("")}</tbody>
          </table>${(data.imports || 0) > history.length
            ? `<p class="muted small-note">${t("Showing the latest {n} of {total} import runs; the others are already in the charts.", { n: num(history.length), total: num(data.imports) })}</p>`
            : ""}` : `<div class="empty">${t("No ZIP imported yet. Backfilled rows appear in Trips and Charging alongside live ones.")}</div>`}
        </section>

        <section class="card">
          <div class="card-head"><h2>${t("EVConduit auto-pull")}</h2><span class="muted">${data.evconduit?.last ? esc(t("checked {when}", { when: ago(data.evconduit.last.at) })) : t("not checked yet")}</span></div>
          <label class="check"><input type="checkbox" data-evc-enabled ${data.evconduit?.enabled ? "checked" : ""}> ${t("Pull new export files automatically (every 6 h)")}</label>
          <input class="gps-device" data-evc-url value="${esc(data.evconduit?.url || "https://backend.evconduit.com")}" placeholder="https://backend.evconduit.com">
          <input class="gps-device" type="password" data-evc-key placeholder="${data.evconduit?.configured ? esc(t("API key saved — leave blank to keep it")) : esc(t("EVConduit API key (evc_…)"))}">
          <button class="chip" data-evc-save>${t("Save")}</button>
          <button class="chip on" data-evc-pull>${t("Pull now")}</button>
          ${data.evconduit?.configured ? `<button class="link" data-evc-clear>${t("Remove key")}</button>` : ""}
          <p class="muted small-note">${t("The key is from your EVConduit profile (the same key the EVConduit integration uses). Only the read-only {list} list is called; each ZIP is fetched through its short-lived signed URL. Files whose window is already recorded are skipped.", { list: "<code>/v1/xpeng/export-files</code>" })}</p>
          ${data.evconduit?.last?.error ? `<div class="error">${esc(data.evconduit.last.error)}</div>` : ""}
        </section>

        <section class="card">
          <div class="card-head"><h2>${t("GPSLogger tracks")}</h2><span class="muted">${t("{n} mapped", { n: num(data.gps?.tracks) })}</span></div>
          ${data.gps?.available
            ? `<p class="muted small-note">${t("Positions for backfilled trips come from {path}. Pick the car's tracker:", { path: `<code>${esc(data.gps.path)}</code>` })}</p>
               <select class="gps-device" data-gps-device>
                 ${(data.gps.devices || []).map((entry) => `<option value="${esc(entry.device)}" ${entry.device === data.gps.device ? "selected" : ""}>${esc(entry.name || entry.device)} · ${t("{n} fixes", { n: num(entry.n) })}</option>`).join("")}
               </select>
               <button class="chip" data-attach-gps>${t("Attach GPS tracks")}</button>`
            : `<p class="muted small-note">${t("No GPSLogger database found at {path}. Backfilled trips stay without a map.", { path: `<code>${esc(data.gps?.path || "/config/gps/gpslogger.db")}</code>` })}</p>`}
          <p class="muted small-note">${t("Only export trips without a track are touched, and only inside the tracker's coverage. Live trips keep the car's own GPS.")}</p>
        </section>

        <section class="card">
          <h2>${t("What backfill does not do")}</h2>
          <p class="muted small-note">${t("Only the period before local recording began is imported: rows that overlap live data are skipped, so a drive the car reported keeps its GPS track. The export has no coordinates of its own, so a backfilled trip has no map. Re-importing an overlapping window is idempotent.")}</p>
        </section>`;
    }

    async _saveEvconduit() {
      const enabled = this.shadowRoot.querySelector("[data-evc-enabled]")?.checked === true;
      const url = this.shadowRoot.querySelector("[data-evc-url]")?.value?.trim();
      const key = this.shadowRoot.querySelector("[data-evc-key]")?.value?.trim();
      const body = { evconduit_enabled: enabled, evconduit_url: url };
      if (key) body.evconduit_key = key;
      try {
        await this._hass.callApi("POST", `${ENDPOINT}/settings`, body);
        this._cache = {};
        await this._loadMeta();
        await this._load(true);
      } catch (err) {
        window.alert(t("Could not save EVConduit settings: {error}", { error: err?.message || err }));
      }
    }

    async _clearEvconduit() {
      if (!window.confirm(t("Remove the stored EVConduit API key and stop auto-pull?"))) return;
      try {
        await this._hass.callApi("POST", `${ENDPOINT}/settings`, {
          evconduit_clear_key: true, evconduit_enabled: false,
        });
        this._cache = {};
        await this._loadMeta();
        await this._load(true);
      } catch (err) {
        window.alert(t("Could not clear the key: {error}", { error: err?.message || err }));
      }
    }

    async _pullEvconduit() {
      try {
        const result = await this._hass.callApi("POST", `${ENDPOINT}/import/evconduit`, {});
        this._cache[`import:${this._days}`] = null;
        await this._load(true);
        window.alert(
          result.enabled === false
            ? t("Enable auto-pull and save a key first.")
            : t("{downloaded} downloaded, {skipped} skipped, {checked} listed.", {
              downloaded: num(result.downloaded), skipped: num(result.skipped), checked: num(result.checked),
            }) + (result.error ? `\n${t("Error: {error}", { error: result.error })}` : ""),
        );
      } catch (err) {
        window.alert(t("EVConduit pull failed: {error}", { error: err?.message || err }));
      }
    }

    async _attachGps() {
      try {
        const result = await this._hass.callApi("POST", `${ENDPOINT}/import/gps`, {});
        this._cache[`import:${this._days}`] = null;
        await this._load(true);
        window.alert(
          result.without
            ? t("{n} trip(s) mapped, {without} without usable fixes.", { n: num(result.attached), without: num(result.without) })
            : t("{n} trip(s) mapped.", { n: num(result.attached) }),
        );
      } catch (err) {
        window.alert(t("Could not attach GPS: {error}", { error: err?.message || err }));
      }
    }

    async _setGpsDevice(device) {
      try {
        await this._hass.callApi("POST", `${ENDPOINT}/settings`, { gps_device: device });
        this._cache = {};
        await this._loadMeta();
        await this._load(true);
      } catch (err) {
        window.alert(t("Could not change the tracker: {error}", { error: err?.message || err }));
      }
    }

    async _promptFolder() {
      const current = this._data()?.directory || "/share/xpeng-data";
      const answer = window.prompt(t("Folder to watch for export ZIPs"), current);
      if (answer === null) return;
      const folder = answer.trim();
      if (!folder.startsWith("/")) { window.alert(t("Enter an absolute path.")); return; }
      try {
        await this._hass.callApi("POST", `${ENDPOINT}/settings`, { import_dir: folder });
        this._cache = {};
        await this._loadMeta();
        await this._load(true);
      } catch (err) {
        window.alert(t("Could not change the folder: {error}", { error: err?.message || err }));
      }
    }

    async _uploadZip() {
      const input = this.shadowRoot.querySelector("input.file");
      const file = input?.files?.[0];
      if (!file) { window.alert(t("Choose a ZIP first.")); return; }
      const form = new FormData();
      form.append("file", file);
      try {
        const path = `/api/${ENDPOINT}/import`;
        let response;
        if (typeof this._hass.fetchWithAuth === "function") {
          response = await this._hass.fetchWithAuth(path, { method: "POST", body: form });
        } else {
          const token = this._hass.auth?.data?.access_token;
          response = await fetch(path, {
            method: "POST",
            headers: token ? { Authorization: `Bearer ${token}` } : {},
            body: form,
          });
        }
        if (!response.ok) {
          const detail = await response.json().catch(() => ({}));
          throw new Error(detail.message || detail.error || `HTTP ${response.status}`);
        }
        this._cache[`import:${this._days}`] = null;
        await this._pollImport();
      } catch (err) {
        window.alert(t("Upload failed: {error}", { error: err?.message || err }));
      }
    }

    async _scanNow() {
      try {
        await this._hass.callApi("POST", `${ENDPOINT}/import/scan`, {});
        await this._pollImport();
      } catch (err) {
        window.alert(t("Scan failed: {error}", { error: err?.message || err }));
      }
    }

    async _pollImport() {
      this._tab = "import";
      this._cache[`import:${this._days}`] = null;
      // A 23 MB export took about three minutes to parse on a real install.
      // The old 20 x 3 s window gave up after a minute and left the page
      // saying "parsing…" with no sign that the import had finished.
      const deadline = Date.now() + 10 * 60 * 1000;
      while (Date.now() < deadline) {
        await this._load(true);
        const data = this._cache[`import:${this._days}`];
        if (data && data.status !== "parsing" && !data.pending) return;
        await new Promise((resolve) => setTimeout(resolve, 3000));
      }
    }

    _reports(data) {
      const months = data.months || [];
      const lifetime = data.lifetime || {};
      return `
        <section class="kpis small">
          ${kpi(t("Lifetime distance"), num(lifetime.distance_km, 0), "km")}
          ${kpi(t("Lifetime charges"), num(lifetime.charges), "", lifetime.charge_kwh ? `${num(lifetime.charge_kwh, 0)} kWh` : "")}
          ${kpi(t("Lifetime trips"), num(lifetime.trips), "")}
          ${kpi(t("Best efficiency"), data.consumption_kwh_100km === null ? "–" : num(data.consumption_kwh_100km, 1), "kWh/100km")}
        </section>
        <section class="card">
          <div class="card-head"><h2>${t("Monthly")}</h2><span class="muted">${t("last 12 months")}</span></div>
          ${months.length ? `<table class="months">
            <thead><tr><th>${t("Month")}</th><th>${t("Distance")}</th><th>${t("Energy")}</th><th>${t("Charged")}</th><th>${t("Trips")}</th><th>${t("Charges")}</th><th>${t("Cost")}</th></tr></thead>
            <tbody>${months.map((month) => `<tr>
              <td>${esc(new Date(`${month.month}-01T00:00:00`).toLocaleDateString(locale(), { month: "short", year: "numeric" }))}</td>
              <td>${num(month.distance_km, 0)} km</td>
              <td>${num(month.energy_kwh, 1)} kWh</td>
              <td>${num(month.charge_kwh, 1)} kWh</td>
              <td>${num(month.trips)}</td>
              <td>${num(month.charges)}</td>
              <td>${month.cost === null ? (month.cost_mixed ? t("mixed") : "–") : esc(money(month.cost, month.currency || data.currency))}</td>
            </tr>`).join("")}</tbody>
          </table>` : `<div class="empty">${t("A month appears once it has a trip or a charge.")}</div>`}
        </section>`;
    }

    async _ensureLeaflet() {
      if (!window.L) {
        if (!this.constructor._leafletLoad) {
          this.constructor._leafletLoad = new Promise((resolve, reject) => {
            const script = document.createElement("script");
            script.src = "/xpeng/vendor/leaflet/leaflet.js";
            script.async = true;
            script.onload = () => resolve();
            script.onerror = () => reject(new Error("Leaflet failed to load"));
            document.head.appendChild(script);
          });
        }
        await this.constructor._leafletLoad;
      }
      if (!this.constructor._leafletCss) {
        const response = await fetch("/xpeng/vendor/leaflet/leaflet.css");
        if (!response.ok) throw new Error("Leaflet CSS failed to load");
        this.constructor._leafletCss = await response.text();
      }
      if (!this.shadowRoot.querySelector("style[data-leaflet]")) {
        const style = document.createElement("style");
        style.dataset.leaflet = "1";
        style.textContent = this.constructor._leafletCss;
        this.shadowRoot.appendChild(style);
      }
    }

    _showMapFallback() {
      const map = this.shadowRoot.querySelector("[data-map]");
      const fallback = this.shadowRoot.querySelector("[data-map-fallback]");
      if (map) map.hidden = true;
      if (fallback) fallback.hidden = false;
    }

    _renderMap() {
      const container = this.shadowRoot.querySelector("[data-map]");
      const trip = this._detail && this._detail.data;
      const track = (trip && trip.track) || [];
      if (!container || track.length < 2) return;
      this._ensureLeaflet()
        .then(() => {
          if (!this.shadowRoot.contains(container)) return;
          const points = track
            .map((point) => [Number(point.lat), Number(point.lon)])
            .filter((point) => Number.isFinite(point[0]) && Number.isFinite(point[1]));
          if (points.length < 2) throw new Error("no usable coordinates");
          const map = window.L.map(container, {
            zoomControl: true,
            attributionControl: true,
          });
          window.L.tileLayer(TILE_URL, {
            maxZoom: 19,
            attribution: TILE_ATTRIBUTION,
          }).addTo(map);
          window.L.polyline(points, {
            color: "#4f46e5", weight: 4, opacity: 0.9, lineJoin: "round",
          }).addTo(map);
          const end = points.length - 1;
          window.L.circleMarker(points[0], {
            radius: 7, color: "#16a34a", fillColor: "#16a34a", fillOpacity: 1, weight: 2,
          }).addTo(map);
          window.L.circleMarker(points[end], {
            radius: 7, color: "#dc2626", fillColor: "#dc2626", fillOpacity: 1, weight: 2,
          }).addTo(map);
          map.fitBounds(points, { padding: [26, 26] });
          setTimeout(() => map.invalidateSize(), 150);
          this._map = map;
        })
        .catch(() => this._showMapFallback());
    }

    _detailView() {
      const detail = this._detail;
      if (!detail) return "";
      if (detail.loading) return `<div class="card skeleton">${t("Loading…")}</div>`;
      if (detail.error) return `<div class="card empty-state"><h2>${t("Could not load")}</h2><p>${esc(detail.error)}</p></div>`;
      const item = detail.data || {};
      return `
        <div class="detail-head">
          <button class="link" data-back>${t("← Back")}</button>
          <h2>${esc(detail.kind === "trip" ? t("Trip") : t("Charge"))} · ${esc(stamp(item.started_at))}</h2>
        </div>
        ${detail.kind === "trip" ? this._tripDetail(item) : this._chargeDetail(item)}`;
    }

    _tripDetail(trip) {
      return `
        <section class="kpis small">
          ${kpi(t("Distance"), num(trip.distance_km, 1), "km")}
          ${kpi(t("Moving time"), duration(trip.moving_s), "", t("{duration} elapsed", { duration: duration(trip.duration_s) }))}
          ${kpi(t("Efficiency"), trip.consumption_kwh_100km === null ? "–" : num(trip.consumption_kwh_100km, 1), "kWh/100km")}
          ${kpi(t("Battery"), trip.soc_start === null ? "–" : `${num(trip.soc_start)}% → ${num(trip.soc_end)}%`, "")}
        </section>
        <section class="card">
          <div class="card-head"><h2>${t("Route")}</h2><span class="muted">${trip.track_source === "gpslogger" ? t("from GPSLogger") : trip.track_complete ? t("from recorded positions") : ((trip.track || []).length === 1 ? t("one recorded position") : t("no positions recorded"))}</span></div>
          ${(trip.track || []).length >= 2
            ? `<div class="map" data-map></div>
               <div class="map-fallback" data-map-fallback hidden>${trackMap(trip.track)}</div>
               <div class="map-legend"><span><i class="dot start"></i>${t("Start")}</span><span><i class="dot end"></i>${t("End")}</span><span class="muted">${t("{n} positions", { n: (trip.track || []).length })} · OpenStreetMap</span></div>`
            : trackMap(trip.track || [])}
        </section>
        <section class="card">
          <div class="pairs wide">
            <div><span>${t("Started")}</span><strong>${esc(stamp(trip.started_at))}</strong></div>
            <div><span>${t("Ended")}</span><strong>${esc(stamp(trip.ended_at))}</strong></div>
            <div><span>${t("Max speed")}</span><strong>${trip.max_speed_kmh === null ? "–" : `${num(trip.max_speed_kmh)} km/h`}</strong></div>
            <div><span>${t("Average speed")}</span><strong>${trip.avg_speed_kmh === null ? "–" : `${num(trip.avg_speed_kmh)} km/h`}</strong></div>
            <div><span>${t("Energy")}</span><strong>${trip.energy_kwh === null ? "–" : `${num(trip.energy_kwh, 2)} kWh`}</strong></div>
            <div><span>${t("Pack temperature")}</span><strong>${trip.pack_temp_min === null ? "–" : `${num(trip.pack_temp_min, 1)}–${num(trip.pack_temp_max, 1)} °C`}</strong></div>
            <div><span>${t("Max acceleration")}</span><strong>${trip.max_long_accel === null ? "–" : `${num(trip.max_long_accel, 2)} m/s²`}</strong></div>
            <div><span>${t("Max braking")}</span><strong>${trip.min_long_accel === null ? "–" : `${num(Math.abs(trip.min_long_accel), 2)} m/s²`}</strong></div>
            <div><span>${t("Max lateral")}</span><strong>${trip.max_lateral_accel === null ? "–" : `${num(trip.max_lateral_accel, 2)} m/s²`}</strong></div>
            <div><span>${t("Steering")}</span><strong>${trip.max_steer_angle === null ? "–" : `${num(trip.max_steer_angle)}°`}</strong></div>
          </div>
          <p class="muted small-note">${t("Energy is estimated from the state-of-charge change, not measured at the motor.")}</p>
        </section>`;
    }

    _chargeDetail(charge) {
      return `
        <section class="kpis small">
          ${kpi(t("Energy"), num(charge.energy_kwh, 1), "kWh", charge.estimated ? t("estimated") : t("measured"))}
          ${kpi(t("Duration"), duration(charge.duration_s), "")}
          ${kpi(t("Peak power"), charge.peak_power_kw === null ? "–" : num(charge.peak_power_kw, 1), "kW", charge.is_dc ? "DC" : "AC")}
          ${kpi(t("Cost"), charge.cost === null ? "–" : money(charge.cost, charge.currency), "", charge.currency || "")}
        </section>
        <section class="card">
          <div class="card-head"><h2>${t("Power curve")}</h2><span class="muted">${t("recorded samples")}</span></div>
          ${lineChart(charge.curve || [], { valueKey: "power_kw", label: "kW" })}
        </section>
        <section class="card">
          <div class="card-head"><h2>${t("Cost")}</h2><span class="muted">${charge.manual_cost ? t("saved total") : t("energy × the configured rate")}</span></div>
          <p class="muted small-note">${t("What this charge actually cost you — enter 0 for a free charge. Leave it empty and save to go back to the configured rate.")}</p>
          <input class="gps-device" type="number" inputmode="decimal" step="0.01" min="0" data-charge-cost value="${charge.manual_cost ? esc(charge.cost) : ""}" placeholder="${charge.cost === null ? t("Total paid") : esc(charge.cost)}" aria-label="${esc(t("Total paid for this charge"))}">
          <button class="chip" data-save-cost>${t("Save cost")}</button>
          ${charge.manual_cost ? `<button class="link" data-clear-cost>${t("Use the rate")}</button>` : ""}
        </section>
        <section class="card">
          <div class="pairs wide">
            <div><span>${t("Battery")}</span><strong>${charge.soc_start === null ? "–" : `${num(charge.soc_start)}% → ${num(charge.soc_end)}%`}</strong></div>
            <div><span>${t("Range")}</span><strong>${charge.range_start_km === null ? "–" : `${num(charge.range_start_km)} → ${num(charge.range_end_km)} km`}</strong></div>
            <div><span>${t("Average power")}</span><strong>${charge.avg_power_kw === null ? "–" : `${num(charge.avg_power_kw, 1)} kW`}</strong></div>
            <div><span>${t("Charger drew")}</span><strong>${charge.energy_input_kwh === null ? "–" : `${num(charge.energy_input_kwh, 2)} kWh`}</strong></div>
            <div><span>${t("Pack voltage")}</span><strong>${charge.pack_volt_min === null ? "–" : `${num(charge.pack_volt_min)}–${num(charge.pack_volt_max)} V`}</strong></div>
            <div><span>${t("Pack temperature")}</span><strong>${charge.pack_temp_min === null ? "–" : `${num(charge.pack_temp_min, 1)}–${num(charge.pack_temp_max, 1)} °C`}</strong></div>
            <div><span>${t("Measured capacity")}</span><strong>${charge.implied_pack_kwh === null ? "–" : `${num(charge.implied_pack_kwh, 1)} kWh`}</strong></div>
            <div><span>${t("Coverage")}</span><strong>${charge.coverage === null ? "–" : `${num(charge.coverage * 100, 0)}%`}</strong></div>
            <div><span>${t("Started")}</span><strong>${esc(stamp(charge.started_at))}</strong></div>
            <div><span>${t("Ended")}</span><strong>${esc(stamp(charge.ended_at))}</strong></div>
          </div>
        </section>`;
    }

    _bindCharts() {
      const boxes = [...this.shadowRoot.querySelectorAll("[data-chart]")].map((box) => {
        const chart = charts[Number(box.dataset.chart)];
        const tip = box.querySelector(".chart-tip");
        const line = box.querySelector(".cursor");
        const dot = box.querySelector(".cursor-dot");
        const bars = box.querySelectorAll(".bar");
        let current = -1;
        const hide = () => {
          bars[current]?.classList.remove("on");
          current = -1;
          tip.hidden = true;
          [line, dot].forEach((element) => element?.setAttribute("visibility", "hidden"));
        };
        const show = (index) => {
          if (index === current) return;
          bars[current]?.classList.remove("on");
          current = index;
          bars[index]?.classList.add("on");
          const [x, y] = chart.points[index];
          line?.setAttribute("x1", x);
          line?.setAttribute("x2", x);
          dot?.setAttribute("cx", x);
          dot?.setAttribute("cy", y);
          [line, dot].forEach((element) => element?.setAttribute("visibility", "visible"));
          const [value, detail] = chart.tip(index);
          tip.querySelector("strong").textContent = value;
          tip.querySelector("span").textContent = detail;
          tip.hidden = false;
          // Beside the point, on the side with more room, so it never covers it.
          const left = (x / chart.width) * box.clientWidth;
          const wanted = x > chart.width / 2 ? left - tip.offsetWidth - 12 : left + 12;
          tip.style.left = `${Math.max(0, Math.min(wanted, box.clientWidth - tip.offsetWidth))}px`;
        };
        const follow = (event) => {
          const rect = box.getBoundingClientRect();
          const x = ((event.clientX - rect.left) / rect.width) * chart.width;
          let nearest = 0;
          chart.points.forEach((point, index) => {
            if (Math.abs(point[0] - x) < Math.abs(chart.points[nearest][0] - x)) nearest = index;
          });
          show(nearest);
        };
        box.addEventListener("pointermove", follow);
        box.addEventListener("pointerdown", follow);
        // A finger that lifts also "leaves": keep what it was pointing at.
        box.addEventListener("pointerleave", (event) => { if (event.pointerType !== "touch") hide(); });
        box.addEventListener("blur", hide);
        box.addEventListener("keydown", (event) => {
          const end = chart.points.length - 1;
          const target = {
            ArrowLeft: current < 0 ? end : Math.max(0, current - 1),
            ArrowRight: current < 0 ? 0 : Math.min(end, current + 1),
            Home: 0, End: end,
          }[event.key];
          if (event.key === "Escape") hide();
          if (target === undefined) return;
          event.preventDefault();
          show(target);
        });
        return { box, hide };
      });
      this.shadowRoot.querySelector(".wrap")?.addEventListener("pointerdown", (event) => {
        boxes.forEach(({ box, hide }) => { if (!box.contains(event.target)) hide(); });
      });
    }

    _bind() {
      this._bindCharts();
      this.shadowRoot.querySelectorAll("[data-tab]").forEach((element) => {
        element.addEventListener("click", () => this._selectTab(element.dataset.tab));
      });
      this.shadowRoot.querySelectorAll("[data-days]").forEach((element) => {
        element.addEventListener("click", () => this._setDays(Number(element.dataset.days)));
      });
      const refresh = this.shadowRoot.querySelector("[data-refresh]");
      if (refresh) refresh.addEventListener("click", () => {
        this._cache = {};
        this._detail = null;
        this._loadMeta().then(() => this._load(true));
      });
      const back = this.shadowRoot.querySelector("[data-back]");
      if (back) back.addEventListener("click", () => { this._detail = null; this._render(); });
      this.shadowRoot.querySelectorAll("[data-kind]").forEach((element) => {
        element.addEventListener("click", () => this._openDetail(element.dataset.kind, element.dataset.id));
      });
      const setRate = this.shadowRoot.querySelector("[data-set-rate]");
      if (setRate) setRate.addEventListener("click", () => this._promptRate());
      const upload = this.shadowRoot.querySelector("[data-upload]");
      if (upload) upload.addEventListener("click", () => this._uploadZip());
      const scan = this.shadowRoot.querySelector("[data-scan]");
      if (scan) scan.addEventListener("click", () => this._scanNow());
      const folder = this.shadowRoot.querySelector("[data-edit-folder]");
      if (folder) folder.addEventListener("click", () => this._promptFolder());
      const attach = this.shadowRoot.querySelector("[data-attach-gps]");
      if (attach) attach.addEventListener("click", () => this._attachGps());
      const gpsDevice = this.shadowRoot.querySelector("[data-gps-device]");
      if (gpsDevice) gpsDevice.addEventListener("change", () => this._setGpsDevice(gpsDevice.value));
      const evcSave = this.shadowRoot.querySelector("[data-evc-save]");
      if (evcSave) evcSave.addEventListener("click", () => this._saveEvconduit());
      const evcPull = this.shadowRoot.querySelector("[data-evc-pull]");
      if (evcPull) evcPull.addEventListener("click", () => this._pullEvconduit());
      const evcClear = this.shadowRoot.querySelector("[data-evc-clear]");
      if (evcClear) evcClear.addEventListener("click", () => this._clearEvconduit());
      const saveCost = this.shadowRoot.querySelector("[data-save-cost]");
      if (saveCost) saveCost.addEventListener("click", () => this._saveChargeCost(false));
      const clearCost = this.shadowRoot.querySelector("[data-clear-cost]");
      if (clearCost) clearCost.addEventListener("click", () => this._saveChargeCost(true));
      const enable = this.shadowRoot.querySelector("[data-enable]");
      if (enable) enable.addEventListener("click", () => this._enableRecording());
      const disable = this.shadowRoot.querySelector("[data-disable]");
      if (disable) disable.addEventListener("click", () => this._disableRecording());
    }
  }

  const STYLE = `
    :host {
      --xc-primary: #4f46e5;
      --xc-primary-soft: rgba(79, 70, 229, .12);
      --xc-bg: var(--primary-background-color, #f4f4f7);
      --xc-card: var(--card-background-color, #ffffff);
      --xc-fg: var(--primary-text-color, #17171a);
      --xc-muted: var(--secondary-text-color, #6b7280);
      --xc-border: var(--divider-color, #e5e7eb);
      --xc-radius: 16px;
      display: block; min-height: 100vh; background: var(--xc-bg); color: var(--xc-fg);
      font-family: var(--paper-font-body1_-_font-family, -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif);
    }
    @media (prefers-color-scheme: dark) {
      :host { --xc-primary: #8b8bf5; --xc-primary-soft: rgba(139, 139, 245, .16);
        --xc-bg: var(--primary-background-color, #0f0f14);
        --xc-card: var(--card-background-color, #17171d);
        --xc-fg: var(--primary-text-color, #f4f4f5);
        --xc-muted: var(--secondary-text-color, #9ca3af);
        --xc-border: var(--divider-color, #2a2a33); }
    }
    .wrap { max-width: 1180px; margin: 0 auto; padding: 24px 20px 40px; }
    header { display: flex; align-items: flex-start; justify-content: space-between; gap: 16px; margin-bottom: 18px; }
    h1 { font-size: 26px; line-height: 1.15; margin: 0 0 4px; font-weight: 650; letter-spacing: -.02em; }
    h2 { font-size: 15px; margin: 0; font-weight: 600; }
    p { margin: 0; }
    .muted { color: var(--xc-muted); font-size: 13px; }
    .header-actions { display: flex; align-items: center; gap: 6px; flex-wrap: wrap; }
    .chip, .icon { border: 1px solid var(--xc-border); background: var(--xc-card); color: var(--xc-fg);
      border-radius: 999px; padding: 6px 12px; font-size: 12px; cursor: pointer; }
    .chip.on { background: var(--xc-primary); border-color: var(--xc-primary); color: #fff; }
    .icon { width: 34px; height: 34px; padding: 0; font-size: 16px; }
    .tabs { display: flex; gap: 4px; padding: 4px; background: var(--xc-card);
      border: 1px solid var(--xc-border); border-radius: 12px; margin-bottom: 16px; overflow-x: auto; }
    .tab { border: 0; background: transparent; color: var(--xc-muted); padding: 8px 14px;
      font-size: 13px; border-radius: 9px; cursor: pointer; white-space: nowrap; }
    .tab.on { background: var(--xc-primary-soft); color: var(--xc-primary); font-weight: 600; }
    .kpis { display: grid; grid-template-columns: repeat(4, minmax(0, 1fr)); gap: 12px; margin-bottom: 16px; }
    .kpis.small { grid-template-columns: repeat(4, minmax(0, 1fr)); }
    .kpi { background: var(--xc-card); border: 1px solid var(--xc-border); border-radius: var(--xc-radius); padding: 14px 16px; }
    .kpi-label { color: var(--xc-muted); font-size: 11px; text-transform: uppercase; letter-spacing: .07em; }
    .kpi-value { font-size: 26px; font-weight: 650; letter-spacing: -.02em; margin-top: 6px; }
    .kpi-unit { font-size: 12px; font-weight: 500; color: var(--xc-muted); margin-left: 5px; }
    .kpi-note { color: var(--xc-muted); font-size: 11px; margin-top: 4px; }
    .card { background: var(--xc-card); border: 1px solid var(--xc-border); border-radius: var(--xc-radius);
      padding: 16px; margin-bottom: 14px; }
    .card-head { display: flex; align-items: baseline; justify-content: space-between; gap: 12px; margin-bottom: 10px; }
    .grid-2 { display: grid; grid-template-columns: 1fr 1fr; gap: 14px; }
    .grid-2 .card { margin-bottom: 14px; }
    .live { display: grid; grid-template-columns: repeat(4, 1fr); gap: 12px; }
    .live-item { display: flex; flex-direction: column; gap: 4px; }
    .live-label { color: var(--xc-muted); font-size: 11px; text-transform: uppercase; letter-spacing: .07em; }
    .live-item strong { font-size: 18px; font-weight: 600; }
    .chart { width: 100%; height: auto; display: block; overflow: visible; }
    .chart .grid { stroke: var(--xc-border); stroke-width: 1; }
    .chart .axis { fill: var(--xc-muted); font-size: 11px; }
    .chart .bar { fill: var(--xc-primary); opacity: .85; }
    .chart .bar.on { opacity: 1; stroke: var(--xc-fg); stroke-width: 1; }
    .chart .cursor { stroke: var(--xc-muted); stroke-width: 1; }
    .chart .cursor-dot { fill: var(--xc-primary); stroke: var(--xc-card); stroke-width: 2; }
    .chart-box { position: relative; touch-action: pan-y; border-radius: 8px; }
    .chart-box:focus { outline: none; }
    .chart-box:focus-visible { outline: 2px solid var(--xc-primary); outline-offset: 4px; }
    .chart-tip { position: absolute; top: 4px; pointer-events: none; white-space: nowrap; padding: 6px 10px;
      background: var(--xc-card); border: 1px solid var(--xc-border); border-radius: 8px; box-shadow: 0 2px 10px rgba(0, 0, 0, .18); }
    .chart-tip[hidden] { display: none; }
    .chart-tip strong { display: block; font-size: 14px; }
    .chart-tip span { display: block; font-size: 12px; color: var(--xc-muted); }
    .chart .start { fill: #16a34a; }
    .chart .end { fill: #dc2626; }
    .row { display: flex; width: 100%; align-items: center; justify-content: space-between; gap: 14px;
      background: transparent; border: 0; border-top: 1px solid var(--xc-border); padding: 11px 2px;
      text-align: left; color: inherit; cursor: pointer; font: inherit; }
    .row:first-of-type { border-top: 0; }
    .row:hover { background: var(--xc-primary-soft); border-radius: 8px; }
    .row-title { font-size: 13.5px; font-weight: 550; }
    .row-sub { font-size: 12px; color: var(--xc-muted); margin-top: 3px; }
    .row-side { text-align: right; white-space: nowrap; }
    .row-value { font-size: 14px; font-weight: 600; }
    .row-value small { font-size: 10px; color: var(--xc-muted); font-weight: 500; }
    .badge { display: inline-block; font-size: 10px; line-height: 1; padding: 3px 6px; border-radius: 6px;
      margin-left: 6px; vertical-align: 1px; background: var(--xc-primary-soft); color: var(--xc-primary); font-weight: 600; }
    .badge.dc { background: rgba(220, 38, 38, .12); color: #dc2626; }
    .badge.ac { background: rgba(22, 163, 74, .12); color: #16a34a; }
    .badge.muted { background: var(--xc-border); color: var(--xc-muted); }
    .empty { color: var(--xc-muted); font-size: 13px; padding: 18px 4px; text-align: center; }
    .empty-state { text-align: left; }
    .empty-state h2 { margin-bottom: 8px; }
    .empty-state p { color: var(--xc-muted); font-size: 13px; line-height: 1.5; }
    .loading { display: flex; align-items: center; gap: 10px; color: var(--xc-muted); font-size: 13px; padding: 18px 4px; }
    .spinner { width: 15px; height: 15px; border: 2px solid var(--xc-border); border-top-color: var(--xc-primary);
      border-radius: 50%; display: inline-block; animation: spin .8s linear infinite; }
    @keyframes spin { to { transform: rotate(360deg); } }
    .error { background: rgba(220, 38, 38, .08); border: 1px solid rgba(220, 38, 38, .3); color: #dc2626;
      padding: 10px 12px; border-radius: 10px; font-size: 13px; margin-bottom: 14px; }
    .link { border: 0; background: transparent; color: var(--xc-primary); font-size: 12px; cursor: pointer; padding: 0; }
    .highlight-grid { display: grid; grid-template-columns: repeat(3, 1fr); gap: 12px; }
    .highlight { background: var(--xc-primary-soft); border-radius: 12px; padding: 12px 14px; }
    .highlight span { display: block; color: var(--xc-muted); font-size: 11px; text-transform: uppercase; letter-spacing: .06em; }
    .highlight strong { display: block; font-size: 20px; margin-top: 6px; }
    .highlight small { color: var(--xc-muted); font-size: 11px; }
    .detail-head { display: flex; align-items: center; gap: 14px; margin-bottom: 14px; flex-wrap: wrap; }
    .pairs { display: grid; grid-template-columns: repeat(3, 1fr); gap: 12px; }
    .pairs.wide { grid-template-columns: repeat(3, 1fr); }
    .pairs div { border-top: 1px solid var(--xc-border); padding-top: 9px; }
    .pairs span { display: block; color: var(--xc-muted); font-size: 11px; }
    .pairs strong { font-size: 14px; font-weight: 600; }
    .battery-now { display: flex; align-items: center; gap: 18px; }
    .ring { width: 108px; height: 108px; border-radius: 50%; flex: 0 0 auto;
      background: conic-gradient(var(--xc-primary) calc(var(--pct) * 1%), var(--xc-border) 0);
      display: grid; place-items: center; position: relative; }
    .ring::after { content: ""; position: absolute; inset: 10px; border-radius: 50%; background: var(--xc-card); }
    .ring span { position: relative; z-index: 1; font-size: 22px; font-weight: 650; }
    .battery-stats { display: grid; grid-template-columns: 1fr 1fr; gap: 10px 18px; flex: 1; }
    .battery-stats span, .tyre span { display: block; color: var(--xc-muted); font-size: 11px; }
    .battery-stats strong, .tyre strong { font-size: 14px; }
    .tyres { display: grid; grid-template-columns: 1fr 1fr; gap: 10px 18px; }
    .small-note { margin-top: 12px; font-size: 11px; line-height: 1.5; }
    .histogram { display: flex; align-items: flex-end; gap: 6px; height: 120px; margin: 8px 0 14px; }
    .hist-col { flex: 1; display: flex; flex-direction: column; align-items: center; gap: 6px; height: 100%; justify-content: flex-end; }
    .hist-bar { width: 100%; background: var(--xc-primary); opacity: .8; border-radius: 4px 4px 0 0; min-height: 3px; }
    .hist-col span { font-size: 9px; color: var(--xc-muted); }
    .months { width: 100%; border-collapse: collapse; font-size: 13px; }
    .months th { text-align: right; color: var(--xc-muted); font-size: 11px; font-weight: 500;
      text-transform: uppercase; letter-spacing: .05em; padding: 6px 8px; border-bottom: 1px solid var(--xc-border); }
    .months th:first-child, .months td:first-child { text-align: left; }
    .months td { text-align: right; padding: 9px 8px; border-bottom: 1px solid var(--xc-border); }
    .months tr:last-child td { border-bottom: 0; }
    .map { width: 100%; height: 420px; border-radius: 12px; background: var(--xc-bg); z-index: 0; }
    .map[hidden], .map-fallback[hidden] { display: none; }
    .map-legend { display: flex; gap: 16px; align-items: center; font-size: 11px; color: var(--xc-muted); margin-top: 6px; }
    @media (max-width: 860px) { .map { height: 320px; } }
    .dot { width: 8px; height: 8px; border-radius: 50%; display: inline-block; margin-right: 5px; }
    .dot.start { background: #16a34a; } .dot.end { background: #dc2626; }
    footer { color: var(--xc-muted); font-size: 11px; text-align: center; margin-top: 8px; }
    .import-note code, .path { background: var(--xc-primary-soft); color: var(--xc-primary);
      padding: 2px 6px; border-radius: 6px; font-size: 12px; }
    .path { display: block; margin: 8px 0 10px; padding: 8px 10px; word-break: break-all; }
    .file { display: block; margin-bottom: 10px; font-size: 13px; color: var(--xc-fg); }
    .gps-device { display: block; width: 100%; margin: 8px 0 10px; padding: 8px 10px;
      border-radius: 8px; border: 1px solid var(--xc-border); background: var(--xc-card);
      color: var(--xc-fg); font-size: 13px; }
    .recording-row { display: flex; align-items: center; justify-content: space-between; gap: 16px; }
    .check { display: flex; align-items: center; gap: 8px; font-size: 13px; margin: 4px 0 10px; }
    .check input { width: auto; }
    .imports .file-cell { text-align: left; max-width: 260px; overflow-wrap: anywhere; }
    .badge.warn { background: rgba(217, 119, 6, .14); color: #d97706; }
    .findings { margin: 0 0 12px; padding-left: 18px; font-size: 13px; line-height: 1.6; }
    .findings li { margin: 2px 0; }
    .flag-on { color: #d97706; }
    .flag-off { color: var(--xc-muted); }
    .flag-unknown { color: var(--xc-muted); font-style: italic; font-weight: 500; }
    .parked-row { cursor: default; }
    .parked-row:hover { background: transparent; border-radius: 0; }
    @media (max-width: 860px) {
      .kpis, .kpis.small { grid-template-columns: repeat(2, minmax(0, 1fr)); }
      .grid-2 { grid-template-columns: 1fr; }
      .live { grid-template-columns: repeat(2, 1fr); }
      .highlight-grid { grid-template-columns: 1fr; }
      .pairs, .pairs.wide { grid-template-columns: repeat(2, 1fr); }
    }
  `;

  if (!customElements.get("xpeng-cardata-panel")) {
    customElements.define("xpeng-cardata-panel", XpengCardataPanel);
  }
})();
