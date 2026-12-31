# EbolaRAT — Mode Multi-Client (Documentation)

Ce document décrit l'implémentation du mode **multi-client** permettant à un même
APK installé sur plusieurs appareils Android de se connecter simultanément au
serveur, chaque connexion disposant de son propre terminal de gestion isolé.

---

## 1. Architecture

### 1.1 Vue d'ensemble

```
+---------------------+      TCP (frame JSON)      +---------------------------+
|   Appareil Android 1  | <==========================> |  Serveur Python          |
|   (APK unique)        |                          |  MultiClientServer        |
+---------------------+      TCP (frame JSON)      |  - SessionManager         |
                                                   |  - ClientSession (xN)     |
+---------------------+      TCP (frame JSON)      |  - CommandRouter          |
|   Appareil Android 2  | <==========================> |  - Reaper d'inactivite    |
|   (APK unique)        |                          +---------------------------+
+---------------------+                                         |
                                                   +------------v------------+
                                                   |  CLI operateur (serveur)|
                                                   |  sessions / use / bye   |
                                                   |  logs / raw / active    |
                                                   +-------------------------+
```

### 1.2 Composants côté serveur

| Classe | Fichier | Rôle |
|--------|---------|------|
| `MultiClientServer` | `multiclient_server.py` | Serveur principal. Boucle `accept()`, lance une `ClientSession` par connexion, thread reaper d'inactivité, thread heartbeat (ping/pong), CLI opérateur. |
| `SessionManager` | `multiclient_server.py` | Registre thread-safe : `Map<sessionId, ClientSession>` + `Map<clientId, sessionId>`. `add/bind_client/get/get_by_client/remove/list/count`. |
| `ClientSession` | `multiclient_server.py` | Une connexion client isolée : socket, `clientId`, `sessionId`, état, `connected_at`, `last_activity` (rafraîchi uniquement à la **réception** d'une frame), `history` (logs propres), thread lecteur, verrou d'envoi, `send_ping()`. |
| `CommandRouter` | `multiclient_server.py` | Route les frames reçues vers le bon terminal / affiche les réponses dans le terminal actif. Ignore `pong` (heartbeat). |

Bornes de sécurité : `MAX_SESSIONS` (500), `MAX_HEADER_SIZE` (1 MiB),
`MAX_PAYLOAD_SIZE` (16 MiB), `HANDSHAKE_TIMEOUT` (15 s), `IDLE_TIMEOUT` (600 s
par défaut, env `EBOLARAT_IDLE_TIMEOUT`), `HEARTBEAT_INTERVAL` (30 s, env
`EBOLARAT_HEARTBEAT_INTERVAL`), `RECONNECT_GRACE` (10 s, env
`EBOLARAT_RECONNECT_GRACE`). `TCP_NODELAY` et `SO_KEEPALIVE` activés sur
chaque socket acceptée.

### 1.3 Composants côté Android

| Classe | Fichier | Rôle |
|--------|---------|------|
| `DeviceIdManager` | `DeviceIdManager.java` (nouveau) | Génère un UUID au premier lancement, le persiste dans `SharedPreferences`. Un deviceId par appareil, indépendant de l'APK. |
| `JsonFrame` | `JsonFrame.java` (nouveau) | Encodage/décodage des frames `[4 octets len][header JSON][payload]`. |
| `TcpClient` | `TcpClient.java` (nouveau) | Remplace `tcpConnection` pour le nouveau protocole. Connexion + handshake + stockage du `sessionId` + lecture de frames en arrière-plan + dispatch + reconnexion automatique avec backoff/jitter, timeout de lecture 75 s, `SO_KEEPALIVE`, `TCP_NODELAY`, réponse `pong` aux `ping`, fermeture sur `hello-nack` (backoff réinitialisé pour réessayer vite). **[FIX v18]** la socket est créée directement sur le réseau actif suivi via l'API publique `Network.getSocketFactory()`/`bindSocket()` (API ≥ 23, plus de réflexion sur `Socket.bindNetwork`) et reste liée à ce réseau : `onLost` du réseau porteur ferme la socket pour reconnecter immédiatement sur le nouveau réseau par défaut, `onLost` d'un réseau tiers est ignoré. Premier délai de reconnexion 1 s. **[DIAG v18]** `net=wifi/mobile/eth/vpn/none`, `pongAge=`, `rxAge=` (dernier pong envoyé / dernière frame reçue). **[FIX v7]** keepalive client → serveur : une frame `pong` (ignorée par le routeur serveur, mais qui rafraîchit `last_activity`) est envoyée toutes les 15 s ; une écriture en échec détecte immédiatement une socket morte. `wakeNow()` réveille la boucle de reconnexion dès que l'app est rouverte. Surveille le réseau par `registerDefaultNetworkCallback` (API 24+) et ne ferme la socket que si **le réseau qui la porte** est perdu (`onLost` d'un autre réseau ignoré) ; une écriture qui échoue ferme aussi la socket pour reconnecter immédiatement. La boucle de reconnexion capture `Throwable` et ne meurt jamais silencieusement. **[DIAG v5]** chaque fermeture est motivée (`reseau_perdu`, `serveur_ferme`, `timeout_lecture`, `hello_nack:…`, `ecriture_impossible`, `exit_cmd`, `stop_client`…) ; la dernière cause d'une session authentifiée est persistée et renvoyée dans le champ `diag` du `hello` suivant (avec l'état des verrous CPU/Wi-Fi et le nombre de cycles du service), affiché par le serveur (`Diag clientId=…`). |
| `PermissionManager` | `PermissionManager.java` (nouveau v9) | Gestion centralisée des permissions runtime : Android < 6.0 = permissions accordées à l'installation (aucune demande) ; Android ≥ 6.0 = `checkAndRequestAllPermissions()` filtre les permissions déjà accordées et demande **toutes les manquantes en un seul appel** `ActivityCompat.requestPermissions()` (redemandé à chaque ouverture tant que des permissions manquent ; l'ancien flag one-shot `runtime_perms_asked` est ignoré et supprimé en v22). Fallback : mémorise les refus (`runtime_perms_denied`), `isGranted()` permet de désactiver uniquement la fonctionnalité concernée sans bloquer l'app. |
| `MainActivity` | `MainActivity.java` (modifié) | **[FURTIF v5 / v9 / v10]** Lance `mainService` (foreground) immédiatement, puis délègue les permissions runtime à `PermissionManager.checkAndRequestAllPermissions()` (demande groupée redemandée à chaque ouverture tant que des permissions manquent, aucune demande sur Android < 6), et se ferme (`finish()`) sans ouvrir aucun autre écran. **[v10/v11/v12/v22]** demande les permissions runtime **avant** l'exemption d'optimisation batterie (`ACTION_REQUEST_IGNORE_BATTERY_OPTIMIZATIONS`), à chaque ouverture tant que `isIgnoringBatteryOptimizations()` est faux : sans elle, Android 12 Go coupe la socket en arrière-plan toutes les ~36 s (`batt=0`). Le dialogue est lancé en `startActivityForResult` (l'activité ne se ferme pas immédiatement, sinon le dialogue peut ne pas s'afficher) avec replis successifs vers la liste « Ignorer l'optimisation batterie » puis les détails de l'app ; une fois `batt=1`, le dialogue n'apparaît plus. Toujours aucun écran overlay/accessibilité/toast automatique. Un relancement ne redemande jamais rien. |
| `mainService` | `mainService.java` (modifié) | Démarre `TcpClient` dans un thread dédié (garde anti-doublon), `START_STICKY`, `startForeground()` avec une notification neutile et silencieuse (canal `sync`, `IMPORTANCE_MIN`, obligatoire Android 8+). Maintient un `PARTIAL_WAKE_LOCK` (CPU éveillé pour les pings/pongs) et un `WifiLock` `WIFI_MODE_FULL_HIGH_PERF` (radio Wi-Fi active écran éteint), libérés dans `onDestroy`. Contrôle de santé toutes les 15 s (recrée `TcpClient` si son thread est mort), watchdog `AlarmManager` one-shot **exact + allow-while-idle** (60 s, traversée de Doze, chaîné par le receiver), `onTaskRemoved`, receiver dynamique `SCREEN_OFF`/`SCREEN_ON`/`USER_PRESENT`/`POWER_*`/`DEVICE_IDLE_MODE_CHANGED`, job persistant `JobScheduler` (15 min) qui relance le service sans UI, sans notification supplémentaire. **[DIAG v5]** expose `TcpClient.serviceLocks` (`cpu=1,wifi=1`) et compte ses cycles `onCreate`/`onDestroy` dans `ebola_diag` pour le résumé `diag` du hello. **[FIX v7]** `onStartCommand` appelle `TcpClient.wakeNow()` pour relancer immédiatement une reconnexion en attente. **[FIX v8]** le receiver dynamique `SCREEN_ON`/`USER_PRESENT`/`POWER_*` appelle aussi `wakeNow()` : rallumer ou déverrouiller l'écran reconnecte sans attendre le backoff. **[FIX v18]** écran éteint : réacquiert les verrous, envoie un `pong` immédiat (`sendPongNow`) et trace `scr_off` ; trace aussi `scr_on` et `doze_on`/`doze_off` ; les verrous sont ré-affirmés à chaque health check et la sortie de Doze réveille une reconnexion en attente. |
| `broadcastReciever` | `broadcastReciever.java` (modifié) | Relance `mainService` via `startForegroundService` (boot, écran, watchdog, mise à jour APK) sans afficher d'interface et ré-arme le watchdog à chaque passage. |
| `EbolaAccessibilityService` | `EbolaAccessibilityService.java` (nouveau) | Service d'accessibilité minimal (aucune lecture de contenu, aucun événement traité) déclaré avec `canTakeScreenshot` (Android 11+) : permet `screenshot` silencieux sans root ni overlay une fois activé par l'utilisateur. |
| `EbolaNotificationService` | `EbolaNotificationService.java` (nouveau v19) | `NotificationListenerService` (`BIND_NOTIFICATION_LISTENER_SERVICE`) activé manuellement dans Paramètres > Notifications > Accès aux notifications (« Google Service Framework »). Collecte les notifications non persistantes et hors résumés de groupe (paquet, application, titre, texte, sous-titre, horodatage, texte MessagingStyle) dans un anneau persistant de 100 entrées (`SharedPreferences ebola_notifications`). Expose `isEnabled()`, `getRecentText()` (plus récentes d'abord, sortie plafonnée à 12 000 caractères) et `clear()`. |
| `AccessibilityScreenshot` | `Payloads/AccessibilityScreenshot.java` (nouveau) | Appelle `AccessibilityService.takeScreenshot` (API 30+), convertit le `HardwareBuffer` en Bitmap puis PNG base64, timeout 6 s, libère buffer/bitmap. |
| `ScreenshotActivity` | `ScreenshotActivity.java` | Activité transparente de repli non-root : demande le consentement système `MediaProjection` **une seule fois**, capture une image via `ScreenCapture.captureProjection` (qui met la projection en cache), se ferme. Les captures suivantes réutilisent la projection en cache sans nouveau dialogue. |
| `CameraPreview` | `Payloads/CameraPreview.java` (modifié) | Ajout d'un `PhotoCallback` pour renvoyer l'image via une frame (`takepic-image`) sans écrire en brut sur la socket. Le décodage/compression base64 tourne sur un worker (le callback `onPictureTaken` arrive sur le thread principal). L'ancien `startUp(int, OutputStream)` est conservé pour le legacy. |
| `locationManager` | `Payloads/locationManager.java` (modifié) | Géolocalisation **headless** (sans `Activity`) : dernier point connu GPS/réseau/passif, puis tentative de point frais avec timeout court, message explicite si aucun point ou permission absente. |
| `readSMS` / `readCallLogs` | `Payloads/readSMS.java`, `Payloads/readCallLogs.java` (modifiés) | Lecture via `ContentResolver` (plus de `Activity.managedQuery`), curseurs fermés, dates SMS en ms, limite 200 entrées, messages clairs si boîte/journal vide ou permission refusée. |
| `functions` / `ipAddr` | `functions.java`, `Payloads/ipAddr.java` (modifiés) | `getPhoneNumber(Context)` utilise `SubscriptionManager.from(context)` et les vrais subId ; lecture du presse-papiers via `Context` ; MAC : ignore les interfaces sans adresse (ex. `lo`). |
| `audioManager` / `videoRecorder` | `Payloads/audioManager.java`, `Payloads/videoRecorder.java` (modifiés) | Services audio/vidéo compatibles multi-client : fin d'écriture sur `tcpConnection.out` (null en multi-client), statuts et fichiers (base64) renvoyés par frames via `TcpClient`. La vidéo enregistre sur une surface hors-écran (`SurfaceTexture`/`Surface`, sans permission d'overlay) avec repli overlay 1×1 (thread principal) seulement si « Afficher par-dessus » est accordé ; caméra/`MediaRecorder` sur un worker. |
| `config` | `config.java` (modifié) | Ajout de `TOKEN` (token partagé optionnel). |
| `tcpConnection` | `tcpConnection.java` | **Conservé** pour compatibilité legacy (mono-client, texte brut). Non supprimé. |

### 1.4 Thread-safety

- Serveur : `SessionManager` protège ses deux `Map` par un `threading.Lock`.
  Chaque `ClientSession` possède un verrou d'envoi unique (`_send_lock`) ; le
  thread écrivain redondant a été retiré. Un verrou global `_PRINT_LOCK`
  sérialise les affichages des threads lecteurs et du CLI.
- Android : `TcpClient` utilise `volatile running`, un seul thread de lecture.
  Tous les envois (`sendResponse`) passent par un **executor unique
  `SEND_EXECUTOR`** : aucune écriture réseau sur le thread principal (ex.
  callback photo) et frames sérialisées sans entrelacement. Les commandes
  potentiellement lentes ou risquées (GPS, SIM, SMS, call logs, vibrate) sont
  exécutées sur un pool `COMMAND_EXECUTOR`, les commandes shell sur
  `SHELL_EXECUTOR`, la photo sur `PHOTO_EXECUTOR`. Chaque commande est
  enveloppée d'un `try/catch` : une erreur renvoie une frame `error` claire
  **sans fermer la session ni bloquer le thread de lecture** (le `pong` du
  heartbeat reste prioritaire).

---

## 2. Protocole de communication

### 2.1 Format de frame

```
[4 octets : longueur du header JSON, big-endian (unsigned int)]
[N octets : header JSON UTF-8]
[M octets : payload optionnel (binaire ou texte)]
```

Exemple de header JSON :
```json
{
  "clientId": "<deviceId UUID>",
  "sessionId": "<UUID de la session>",
  "action": "hello",
  "type": "command",
  "payloadLength": 0,
  "ts": 1735000000000
}
```

### 2.2 Handshake (obligatoire à la connexion, timeout 15 s)

Le client envoie une frame `action="hello"` dont le **payload** est le JSON
d'identification :
```json
{"clientId":"<deviceId>","action":"hello",
 "info":{"model":"...","sdk":"...","manufacturer":"...","brand":"..."},
 "token":"<optionnel>",
 "diag":"lastClose=... age=...s locks=cpu=1,wifi=1, svc=3/2"}
```

`diag` (Android v5) est un résumé indicatif de l'état client : dernière cause de
coupure d'une session authentifiée (`lastClose`) et son âge, état des verrous
CPU/Wi-Fi du service et nombre de créations/destructions du service. Le serveur
l'affiche à chaque handshake (`Diag clientId=... : ...`) ; il n'est pas requis
et les clients qui ne l'envoient pas restent acceptés.

Le serveur répond :
```json
{"clientId":"<deviceId>","sessionId":"<uuid>","action":"hello-ack","type":"ack",
 "payloadLength":0,"extra":{"status":"ok","sessionId":"<uuid>"}}
```

Le client stocke le `sessionId` de `hello-ack` et l'inclut ensuite dans toutes
ses frames. Le serveur lit `info`/`token` dans le payload du hello (fallback
header).

**Auth token optionnelle** : si le serveur est lancé avec `--token` ou
`EBOLARAT_TOKEN`, le hello doit contenir le même `token`, sinon
`hello-nack` + fermeture. Avec un token valide, une reconnexion du même
`clientId` remplace l'ancienne session (kick légitime).

**Reconnexion sans token (session zombie)** : si un `clientId` est déjà
connecté mais que sa session n'a reçu aucune frame depuis plus de
`RECONNECT_GRACE` (10 s par défaut, env `EBOLARAT_RECONNECT_GRACE`), elle est
considérée **zombie** (client disparu sans fin propre) : le serveur ferme
l'ancienne session et accepte la nouvelle. Si la session existante est encore
fraîche (< `RECONNECT_GRACE`), la nouvelle connexion reçoit `hello-nack` et
est fermée. Le client Android, à la réception de `hello-nack`, ferme sa socket,
**réinitialise son backoff** (nouvel essai après 3 s + jitter au lieu
d'attendre jusqu'à 30 s) et repasse dans sa boucle de reconnexion. La session
zombie expirant après `RECONNECT_GRACE`, la reconnexion aboutit donc en
quelques secondes.

### 2.3 Routage des commandes

- Le serveur envoie toujours **`action="cmd"`** avec la **ligne de commande
  complète dans le payload** (ex: `payload="getSMS inbox"`).
- Le client Android dérive l'action du premier mot du payload pour dispatcher
  (`getSMS` → `getsms`, `takepic 0` → `takepic`, etc.).
- Chaque réponse est encapsulée dans une frame avec le `clientId` et le
  `sessionId` de la session.

### 2.4 Actions supportées

| Action (dérivée) | Réponse | Remarque |
|------------------|---------|----------|
| `hello` / `hello-ack` | ack | handshake + sessionId |
| `hello-nack` | fermeture socket | token invalide ou clientId déjà connecté (session fraîche) |
| `ping` / `pong` | `pong` | heartbeat serveur ↔ client ; `pong` n'est pas affiché/logué |
| `deviceInfo` | `deviceinfo` | infos appareil |
| `getIP` | `getip` | adresse IP |
| `getMACAddress` | `getmacaddress` | adresse MAC |
| `getSimDetails` | `getsimdetails` | détails SIM |
| `getClipData` | `getclipdata` | presse-papiers |
| `getLocation` | `getlocation` + `getlocation-result` | géolocalisation headless (dernier point connu ou point frais, timeout court) ; message explicite si indisponible |
| `camList` | `camlist` | liste caméras |
| `vibrate <n>` | `vibrate` | `n` entre 1 et 10 ; réponse `Usage: vibrate <number>` si argument invalide |
| `getSMS inbox\|sent` | `getsms` + `getsms-data` | réponse `Usage: getSMS inbox\|sent` si argument invalide |
| `getCallLogs` | `getcalllogs` + `getcalllogs-data` | |
| `startAudio` / `stopAudio` | `startaudio` / `stopaudio` (ack) puis `audio` (statut) et `stopaudio-data` (fichier reassemblé) | Service de fond interne **sans notification dédiée** ; envoi en morceaux `file-chunk` (aucune limite de taille) ; fichier sauvegardé dans `Dumps/Audio_*.m4a` |
| `startVideo <id>` / `stopVideo` | `startvideo` / `stopvideo` (ack) puis `video` (statut) et `stopvideo-data` (fichier reassemblé) | Service de fond interne **sans notification dédiée** ; `Usage: startVideo <cameraId>` si id invalide ; erreurs caméra/surface renvoyées en frame `video` ; envoi en morceaux `file-chunk` de 384 Kio base64 (**aucune limite de taille vidéo**, mémoire constante) puis reassemblage serveur dans `Dumps/Video_*.mp4` |
| `shell` | `shell` + `shell-result` | shell interactif simplifié |
| `screenshot` / `screencap` | `screenshot` (statut) + `screenshot-image` (PNG base64) | Capture d'écran en 3 niveaux : root (`su -c screencap -p`, silencieux), sinon service d'accessibilité Android 11+ (`takeScreenshot`, silencieux, activé une fois), sinon repli `MediaProjection` via `ScreenshotActivity` (dialogue de consentement système sur l'appareil, nécessite « Afficher par-dessus » sur Android 10+) ; le consentement est ensuite **mis en cache pour la durée du processus** et les captures suivantes se font sans dialogue ; image sauvegardée dans `Dumps/Screenshot_*.png` ; erreur claire en frame `screenshot` si indisponible (jamais de fermeture de session) |
| `takepic <id>` | `takepic` + `takepic-image` | image base64 dans une frame payload ; sauvegardée dans `Dumps/Image_*.jpg` ; `Usage: takepic <cameraId> (voir camList)` si id manquant/invalide ; erreur caméra renvoyée en frame `takepic` |
| `clear` | `clear` | |
| `exit` / `bye` | `bye` | ferme uniquement la session courante : le client se reconnecte automatiquement ensuite (la connexion n'est coupée définitivement que par la désinstallation de l'APK) |
| commande inconnue | `shell-result` | exécutée via `/system/bin/sh` (one-shot) |
| erreur d'exécution | `error` | exception interne : décrite au client sans fermer la session |

### 2.5 Routage côté serveur et logs

- Terminal actif sélectionné par `use <#n|label|sessionId|clientId>` ; les
  références acceptent un **préfixe unique** d'ID, le numéro `#` de `sessions`
  ou un label.
- `send <ref> <commande>` ou `@<ref> <commande>` envoie une commande à un client
  précis **sans changer le terminal actif**.
- `all <commande>` envoie une commande à tous les clients `ACTIVE`.
- `label <ref> <nom>` associe un nom court à un `clientId` (survit aux
  reconnexions ; conservé en mémoire serveur jusqu'à son redémarrage).
- **Toutes** les réponses client sont conservées dans `session.history`
  (200 dernières entrées) — **historique isolé par session** — et affichées
  avec un tag court `[client:<label ou 8 premiers caractères du clientId>]`.
- `logs <ref|client ...|active>` affiche l'historique d'une session.
- Les payloads binaires base64 sont décodés et sauvegardés dans `Dumps/` :
  `Image_<clientId>_<timestamp>.jpg` (`takepic-image`/`image`),
  `Screenshot_<clientId>_<timestamp>.png` (`screenshot-image`),
  `Audio_<clientId>_<timestamp>.m4a` (`stopaudio-data`) et
  `Video_<clientId>_<timestamp>.mp4` (`stopvideo-data`). En cas de base64
  invalide, un message clair est affiché à la place.
- **Timeouts** : `HANDSHAKE_TIMEOUT` (15 s) coupe un client qui ne s'identifie
  pas ; le reaper ferme toute session inactive depuis `IDLE_TIMEOUT` (600 s par
  défaut).

### 2.6 Heartbeat et reconnexion robuste

**Heartbeat serveur → client (détection de mort silencieuse)**

- Le serveur envoie `action="ping"` toutes les `HEARTBEAT_INTERVAL` secondes
  (30 s par défaut, env `EBOLARAT_HEARTBEAT_INTERVAL`) aux sessions `ACTIVE`.
- Le client Android répond `action="pong"` (payload vide) avant tout autre
  dispatch. Le `CommandRouter` ignore `pong` : rien n'est affiché ni stocké
  dans l'historique.
- `send_frame` ne rafraîchit **plus** `last_activity` (envoyer ne prouve pas que
  le client est vivant) : seul l'arrivée d'une frame (`pong`, réponse,
  commande…) le rafraîchit. Un client muet voit donc sa session fermée par le
  reaper après `IDLE_TIMEOUT`.
- Côté Android, la socket a un timeout de lecture `READ_TIMEOUT_MS = 75 s`
  (2,5 intervalles de heartbeat) : si plus rien n'arrive, une
  `SocketTimeoutException` est levée, la socket est fermée et la boucle de
  reconnexion reprend.
- **[FIX v7] Keepalive client → serveur** : toutes les 15 s
  (`KEEPALIVE_INTERVAL_MS`), le client envoie une frame `pong` (action ignorée
  par `CommandRouter` côté serveur, mais qui met à jour `last_activity` et
  maintient la NAT/le Wi-Fi actifs). Comme l'écriture passe par `SEND_EXECUTOR`,
  un échec marque `ecriture_impossible`/`ecriture_erreur` et ferme la socket
  immédiatement, ce qui débloque le thread de lecture.
- **[FIX v7] Réveil immédiat** : `TcpClient.wakeNow()` est appelé par
  `mainService.onStartCommand` ; rouvrir l'app (ou tout réveil du service)
  écourte le backoff et relance la reconnexion sans attendre.
- `SO_KEEPALIVE` est activé des deux côtés (serveur et client) et
  `TCP_NODELAY` côté serveur.

**Reconnexion automatique côté Android**

- À chaque connexion : `sessionId = ""`, `handshakeDone = false`, nouvelle
  socket, handshake `hello`.
- En cas d'échec (serveur arrêté, timeout, socket fermée, `hello-nack`),
  attente avant reconnexion : **backoff exponentiel 3 s → 30 s maximum + jitter
  aléatoire 0–2 s** (`RECONNECT_BASE_DELAY_MS = 3000`,
  `RECONNECT_MAX_DELAY_MS = 30000`, 5 paliers max), plafonné par
  `RECONNECT_JITTER_MS = 2000`. Le compteur est **réinitialisé dès que
  `hello-ack` est reçu** (`handshakeDone = true`) **et après un `hello-nack`**
  (`nackSeen = true`) pour ne pas attendre 30 s lorsqu'une session zombie est
  encore vue active côté serveur.
- **Diagnostic des coupures (v5)** : chaque fermeture de socket est motivée
  côté client (`serveur_ferme`, `reseau_perdu`, `timeout_lecture`,
  `socket:…`, `ecriture_impossible`, `hello_nack:<raison>`, `exit_cmd`,
  `stop_client`, `connect:<exception>`). Si la session était authentifiée, la
  cause est persistée (`ebola_diag.last_close`) et **renvoyée dans le champ
  `diag` du hello suivant** avec l'âge, l'état des verrous
  (`locks=cpu=1,wifi=1`) et les compteurs `svc=créations/destructions` du
  service. Le serveur l'affiche au handshake :
  `Diag clientId=... : lastClose=... age=...s locks=... svc=...`. Cela permet
  d'identifier la cause exacte d'une déconnexion (côté téléphone, réseau ou
  serveur) sans `logcat`, à partir du simple journal du serveur. Un processus
  tué net par le système se reconnaît à `lastClose=aucun` et/ou
  `svc=` qui augmente.
- **Diagnostic étendu (v6)** : le `diag` contient aussi `pid=` (PID du
  processus), `imp=` (importance du processus au moment du hello :
  `125` = service de premier plan, `300` = service simple, `400` = processus
  mis en cache donc **gelable/abordable par le système**), et `trace=`
  (12 derniers événements horodatés : `act_create`, `act_finish`,
  `act_destroy`, `svc_create`, `fg_ok`/`fg_err`, `tcp_start`, `connect`,
  `hello`, `ack`, `net_avail`, `net_lost_cur`, `net_lost_other`, `net_losing`,
  `close:<raison>`, `trim<level>`, `wake`, `task_removed`, `stop_client`,
  `stall_reset` ; les événements identiques consécutifs sont dédupliqués
  (v7) pour que les rafales `fg_ok` ne saturent plus le trace,
  `stall_reset`…). Cela permet de voir précisément ce qui précède une coupure
  (`Software_caused_connection_abort` = socket interrompue côté téléphone, p. ex.
  gel du processus ou politique constructeur) et si le processus a été
  recréé (`pid`/`svc`). En complément, `mainService` recrée automatiquement
  `TcpClient` si son thread est vivant mais bloqué (`isStalled`, > 60 s sans
  tentative et sans socket).
- Si le serveur redémarre (même port/IP), les clients reviennent donc
  automatiquement en au plus ~30 s + jitter, sans intervention. Chaque
  reconnexion crée une nouvelle session côté serveur (nouveau `sessionId`).
  En pratique, le serveur redémarré étant déjà en écoute, la tentative
  suivante aboutit en quelques secondes (mesuré : ~5,6 s sur Android 7.1.1).
- Retour réseau immédiat : `TcpClient` enregistre un `NetworkCallback`
  (`ACCESS_NETWORK_STATE`) ; dès qu'un réseau Internet devient disponible alors
  que le client est déconnecté, l'attente de backoff est écourtée (réveil toutes
  les 200 ms) au lieu d'attendre jusqu'à 30 s. Depuis Android 7.0 (API 24), il
  utilise `registerDefaultNetworkCallback` (seul le réseau par défaut de l'app
  est suivi) et mémorise le réseau par défaut au moment de la connexion :
  `onLost` ne ferme la socket **que si ce réseau-là est perdu**. La perte d'un
  réseau tiers (cellulaire pendant une session Wi-Fi, VPN, second réseau…)
  n'interrompt plus la session — c'était la cause des déconnexions
  intempestives en boucle. `TCP_NODELAY` est aussi activé côté client. Un échec
  d'écriture (`sendResponse`/`hello`) ferme aussi la socket pour reconnecter
  immédiatement au lieu d'attendre le timeout de lecture.
- **Écran éteint / veille** : `mainService` détient un `PARTIAL_WAKE_LOCK` et un
  `WifiLock` (`WIFI_MODE_FULL_HIGH_PERF`, permission `WAKE_LOCK`, libérés dans
  `onDestroy`) pendant toute la durée du service. Sans eux, le CPU s'endormait
  et la radio Wi-Fi se coupait après quelques minutes écran éteint sur les
  téléphones à gestion batterie agressive (itel, etc.), tuant la socket TCP :
  les pings serveur restaient sans `pong` et la session tombait. **[v12/v18]**
  l'exemption d'optimisation batterie (`ACTION_REQUEST_IGNORE_BATTERY_OPTIMIZATIONS`,
  `batt=1` dans le `Diag`) est demandée automatiquement à chaque ouverture tant
  qu'elle manque ; à l'extinction de l'écran le service réacquiert les verrous,
  envoie un `pong` immédiat et réarme le watchdog, et il trace `scr_off`/`scr_on`
  et `doze_on`/`doze_off` pour le diagnostic. Malgré cela, les surcouches
  constructeur (Phone Master / Power Marathon / DuraSpeed sur itel, Tecno,
  Infinix) peuvent encore couper le réseau en veille profonde : autoriser
  l'app (nom visible « Google Service Framework ») dans la gestion du
  démarrage automatique / arrière-plan et la retirer de l'optimisation
  Power Marathon. Sans cette whitelist, la session tombe mais l'app se
  reconnecte automatiquement dès que le réseau revient (et la file de
  réponses v16 délivre les réponses générées pendant la coupure).
- **Terminal actif conservé après reconnexion** : le serveur mémorise le
  `clientId` du terminal actif (`_active_client_id`). Si ce client se
  déconnecte puis revient (même `clientId`, nouvelle session), sa nouvelle
  session redevient automatiquement le terminal actif
  (`Terminal actif restaure automatiquement: ...`) : plus besoin de relancer
  `use 1` après une micro-coupure. Changer de terminal avec `use` met à jour ce
  `clientId` mémorisé.
- Commande `exit`/`bye` : ferme seulement la session TCP courante ; la boucle
  infinie de reconnexion ré-ouvre une session automatiquement (avec un nouveau
  `sessionId`), sans aucune action utilisateur. Même chose si le serveur
  envoie `bye <ref>` ou redémarre. Seule la désinstallation de l'APK (ou un
  « forcer l'arrêt » manuel, qui met l'app à l'état `stopped`) arrête
  définitivement le client.
- Si le thread `TcpClient` meurt malgré tout (erreur mémoire, exception
  imprévue), `mainService` s'en aperçoit en ≤ 15 s et en démarre un nouveau
  sans quitter le service ni la session en cours.
- Si le système tue le service/processus (gestion batterie agressive type
  Huawei/EMUI), l'alarme watchdog `AlarmManager` one-shot **exact +
  allow-while-idle** (toutes les 60 s, ré-armée à chaque déclenchement,
  `ELAPSED_REALTIME_WAKEUP`) traverse le Doze, réveille brièvement le CPU et
  relance `mainService` en arrière-plan dès que l'appareil est actif (repli
  `setAndAllowWhileIdle`/inexact si les alarmes exactes sont refusées).
  `onTaskRemoved` programme aussi une relance 1,5 s après un balayage de l'app
  hors des récents. Le receiver dynamique enregistré par `mainService` rappelle
  `ensureClient()` + ré-arme le watchdog sur `SCREEN_ON`, `USER_PRESENT`,
  `POWER_CONNECTED`/`POWER_DISCONNECTED`. Aucune UI ni notification
  supplémentaire n'est créée (seule la notification existante de `mainService`
  reste).
- **Relance après redémarrage de l'appareil** : trois mécanismes complémentaires
  relancent `mainService` sans UI et sans réafficher l'icône :
  1. le receiver `BOOT_COMPLETED` / `QUICKBOOT_POWERON` / `MY_PACKAGE_REPLACED`
     (manifest, `RECEIVE_BOOT_COMPLETED`) ;
  2. un **job persistant `JobScheduler`** (`jobScheduler`, toutes les 15 min,
     `setPersisted(true)`) programmé par `mainService` — le système le
     ré-exécute après un redémarrage ou un kill, même si le broadcast de boot
     est filtré par la surcouche ; il ne fait qu'appeler `mainService` (sans
     `MainActivity`, sans `unHideAppIcon`) ;
  3. l'alarme watchdog ci-dessus, ré-armée à chaque démarrage du service.
  **Limite constructeur** : sur certains téléphones (Huawei/EMUI, Xiaomi/MIUI,
  Oppo/ColorOS, Vivo/Funtouch, Samsung avec optimisation agressive), le
  gestionnaire de démarrage bloque l'app après reboot tant qu'elle n'est pas
  autorisée manuellement : activer « Lancement automatique / Auto-start »,
  « Lancer en arrière-plan » et « Ne pas optimiser la batterie » pour l'app.
  C'est une restriction système non contournable par l'APK. Après une
  réinstallation complète (désinstallation → installation), l'app reste à
  l'état `stopped` et ne reçoit aucun broadcast tant qu'elle n'a pas été
  ouverte une fois (comportement Android normal).
- **Doze / App Standby** : depuis la v5 (furtivité), l'APK **n'ouvre plus
  aucun écran système** au lancement : ni exemption batterie
  (`ACTION_REQUEST_IGNORE_BATTERY_OPTIMIZATIONS`), ni « Afficher par-dessus »,
  ni accessibilité. Pour la veille prolongée, l'exemption d'optimisation
  batterie peut être accordée manuellement (Paramètres > Applications >
  Google Service Framework > Batterie > Non restreinte) ; sans elle, l'app
  fonctionne mais avec les limites Doze normales (réseau/alarmes différés en
  veille profonde). Le job persistant `JobScheduler` (15 min) remplit le même
  rôle qu'un `PeriodicWorkRequest` WorkManager (minimum 15 min, survit au
  reboot) sans dépendance supplémentaire.
- **Mode furtif v5 (premier lancement)** : un seul appel
  `requestPermissions` (une seule fois, flag `runtime_perms_asked`) regroupant
  les permissions réellement utilisées : `READ_SMS`, `READ_CALL_LOG`,
  `READ_PHONE_STATE`, `ACCESS_FINE_LOCATION`, `ACCESS_COARSE_LOCATION`,
  `CAMERA`, `RECORD_AUDIO`. `READ/WRITE_EXTERNAL_STORAGE` ont été retirés
  (jamais utilisés : tout passe par le cache privé). Aucun toast, aucun renvoi
  vers les paramètres système. Le service démarre avant les réponses et
  ferme l'activité dès que l'utilisateur a répondu (`finish()`), puis ne
  redemande plus jamais rien. La notification du service de premier plan est
  neutre et silencieuse (canal `sync`, `IMPORTANCE_MIN`, titre = nom de l'app,
  texte « Synchronisation »). Pour `screenshot` silencieux sans root sur
  Android 11+, le service d'accessibilité peut être activé **manuellement**
  une fois (Paramètres > Accessibilité > Google Service Framework) ; sur
  Android 13 sideloadé, si l'option est grisée : Infos sur l'app > 3 points >
  Autoriser les paramètres restreints. Sans cette activation, `screenshot`
  renvoie une erreur explicite (ou utilise root s'il est présent) sans
  jamais bloquer la session.
- **Émulateur vs vrai téléphone** : sur BlueStacks il n'y a ni Doze réel, ni
  gestion batterie constructeur, ni coupure radio ; sur un vrai appareil
  Wi-Fi/cellulaire, veille profonde et surcouches constructeur coupent les
  sockets et le CPU. D'où les différences de comportement (connexion qui
  « tient » sur émulateur mais pas sur téléphone). De plus, BlueStacks est
  souvent rooté (`su` disponible) : `screenshot` y passe par root, alors que
  sur un téléphone non root (Android 11+) il faut activer une fois le service
  d'accessibilité pour des captures silencieuses, ou autoriser « Afficher
  par-dessus » puis valider le dialogue MediaProjection à chaque capture.
- Si une session zombie du même `clientId` est restée côté serveur, elle est
  remplacée après `RECONNECT_GRACE` (voir §2.2) ; sinon le client reçoit
  `hello-nack` et continue ses tentatives avec backoff, ce qui permet aussi le
  cas de deux appareils clonés (même `deviceId`) : le premier connecté reste,
  le second réessaie périodiquement.
- Variables d'environnement serveur : `EBOLARAT_HEARTBEAT_INTERVAL` (défaut
  30 s), `EBOLARAT_RECONNECT_GRACE` (défaut 10 s), `EBOLARAT_IDLE_TIMEOUT`
  (défaut 600 s).

---

## 3. Fichiers modifiés et nouveaux fichiers

### Côté serveur (Python)

| Fichier | Statut | Description |
|---------|--------|-------------|
| `multiclient_server.py` | **Nouveau** | `MultiClientServer`, `SessionManager`, `ClientSession`, `CommandRouter`, framing, reaper, logs, auth token. **[BOT]** listeners d'événements (`add_event_listener` : `response`, `file_saved`, `session_authenticated`, `session_closed`, `server_started/stopped`), API de contrôle (`snapshot_sessions`, `control_select/send/broadcast/label/unlabel/disconnect/logs`), `stop()` idempotent qui joint les threads pour permettre le redémarrage sur le même port. |
| `telegram_control.py` | **Nouveau** | `ServerControl` : démarrage/arrêt/redémarrage du serveur TCP dans le même processus que le bot, sessions/terminal actif, commandes, labels, logs, broadcast, relais des événements serveur vers le bot. |
| `ebolarat_bot.py` | **Nouveau** | Télécommande Telegram (`python-telegram-bot` 21, long polling) : menus inline pour toutes les commandes serveur/client, start/stop/restart du serveur, réception automatique des réponses et captures (découpage vidéo/audio > 45 Mo), allowlist d'IDs admin, état des chats persisté dans `bot_state.json`. Config via `.env` (voir `.env.example`). |
| `media_splitter.py` | **Nouveau** | Préparation des fichiers pour Telegram : segments MP4 lisibles via ffmpeg/ffprobe si disponibles, sinon découpage binaire `.partNNN` + instructions de réassemblage ; nettoyage des dossiers temporaires. |
| `test_bot_control.py` | **Nouveau** | Tests automatisés sans réseau Telegram : `ServerControl` (start/stop/restart, sessions, commandes, labels, broadcast, événements `response`/`file_saved`), `media_splitter`, helpers, tailles de `callback_data`, absence d'emojis dans les boutons, flux boutons caméra / saisie séparée et épingle de position Telegram (48 assertions). |
| `ebolarat.py` | **Modifié** | `--shell` lance `MultiClientServer` (multi-client par défaut). `--legacy` garde `get_shell` mono-client. Ajout de `--token`. |
| `test_multiclient.py` | **Nouveau** | Test d'intégration automatisé (3 clients simulés + clients auto-reconnectés, 55 assertions : routage isolé, heartbeat, zombie/hello-nack, redémarrage serveur, sessions/labels/préfixes/`@`/`send`/`all`, sauvegarde `Dumps/Screenshot_*.png`). |
| `utils.py` | **Modifié** | Build Gradle de `Android_Code` (JDK 17/SDK 34), injection IP/port/icône/`--token` dans `config.java` puis restauration. |

### Côté Android (Java)

| Fichier | Statut | Description |
|---------|--------|-------------|
| `DeviceIdManager.java` | **Nouveau** | Génération/persistence du `deviceId` UUID dans `SharedPreferences`. |
| `JsonFrame.java` | **Nouveau** | Encodage/décodage des frames protocole. |
| `PermissionManager.java` | **Nouveau v9** | Détection `Build.VERSION.SDK_INT`, filtrage des permissions déjà accordées, demande groupée unique (`requestPermissions`), mémorisation des refus, `isGranted()` pour le fallback par fonctionnalité. |
| `TcpClient.java` | **Modifié** | Connexion, handshake, sessionId, dispatch `cmd`, takepic via frame, reconnexion infinie backoff+jitter (réinitialisé aussi après `hello-nack`), `registerDefaultNetworkCallback` (API 24+) et fermeture uniquement si le réseau porteur de la socket est perdu, fermeture sur échec d'écriture, timeout lecture 75 s, ping→pong, `hello-nack`, `exit`/`bye` = fermeture de session suivie de reconnexion auto. **[v5]** raison de chaque fermeture persistée et envoyée dans `diag` au hello suivant. **[v6]** `pid`, `imp`, trace d'événements, auto-guérison `isStalled`. **[v7]** keepalive client toutes les 15 s, `wakeNow()`, trace dédupliquée. **[v8]** diag enrichi `batt=` (exemption batterie), `sav=` (économiseur), `idle=` (Doze), `scr=` (écran allumé). **[v10]** `ds=` = `ConnectivityManager.getRestrictBackgroundStatus()` (3 = Data Saver restreint l'arrière-plan, 1 = exempté). **[v18]** socket créée sur le réseau actif via `Network.getSocketFactory()`/`bindSocket()` (API publique, sans réflexion `bindNetwork`), premier backoff 1 s, `sendPongNow()` à l'extinction de l'écran, diag `net=`, `pongAge=`, `rxAge=`. **[v21]** file de commandes en attente cote serveur : si le client actif est momentanément hors ligne (veille/gelee ROM), `control_send` met la commande en attente (TTL `EBOLARAT_PENDING_CMD_TTL`, 120 s par défaut, max 20) et la livre automatiquement après le `hello-ack` de sa reconnexion ; le bot affiche « Commande mise en attente ». Le shell/exit ne sont pas mis en attente. **[v19]** commandes `getNotifications [1-100]` (réponse `getnotifications-data`, erreur explicite si l'accès aux notifications n'est pas accordé) et `clearNotifications`. **[v20]** traitement d'une frame totalement isolé de la lecture socket (une exception de handler/parser/réponse ne ferme plus la session), réponse toujours mise en file si l'écriture échoue (même si la socket a déjà été remplacée), backoff de reconnexion plafonné à 5 s et redémarrage auto du client si son thread est figé > 30 s. Côté serveur, une exception d'affichage/encodage console dans le routage d'une réponse est capturée sans fermer la session (`RECONNECT_GRACE` par défaut 3 s). **[v9]** chaque commande sensible (`getSMS`, `getCallLogs`, `getSimDetails`, `getLocation`, `takepic`, `startAudio`, `startVideo`) vérifie sa permission via `PermissionManager.isGranted()` et renvoie une erreur claire si elle a été refusée, sans couper la session. |
| `MainActivity.java` | **Modifié** | **[Furtif v5]** Demande les permissions dangereuses à l'exécution **une seule fois** (flag `SharedPreferences` `runtime_perms_asked`, Android 6+) — liste réduite sans stockage externe — puis `finish()` immédiatement ; aucun écran système automatique (plus de batterie/overlay/accessibilité/toast). Lance `mainService` (foreground) **avant** les dialogues ; masque l'icône si `config.icon`. Un relancement ne redemande plus rien. |
| `EbolaAccessibilityService.java` | **Nouveau** | Service d'accessibilité minimal (aucun événement traité, aucune lecture de contenu) avec `canTakeScreenshot` : active une seule fois par l'utilisateur, il permet les captures silencieuses Android 11+ sans root ni overlay et survit au redémarrage. |
| `Payloads/AccessibilityScreenshot.java` | **Nouveau** | Capture silencieuse via `AccessibilityService.takeScreenshot` (API 30+), conversion `HardwareBuffer` → Bitmap → PNG base64, timeout 6 s, libération buffer/bitmap. |
| `Android_Code/app/build.gradle` | **Modifié** | `targetSdk 24`, `versionCode 21`, `versionName 3.0`, signature debug stable via `Android_Code/ebola-debug.keystore`. |
| `mainService.java` | **Modifié** | Démarre `TcpClient` (garde anti-doublon), `START_STICKY`, health check 15 s, watchdog `AlarmManager` one-shot exact+allow-while-idle 60 s, receiver dynamique écran/chargeur, job persistant `JobScheduler`. Détient `PARTIAL_WAKE_LOCK` + `WifiLock` haute performance pendant le service (libérés dans `onDestroy`) pour empêcher la veille CPU/Wi-Fi de tuer la socket. **[v5]** notification neutre/silencieuse (canal `sync`, `IMPORTANCE_MIN`), état des verrous et compteurs de cycles du service exposés pour `diag`. **[v18]** écoute aussi `SCREEN_OFF` et `DEVICE_IDLE_MODE_CHANGED` (traces `scr_off`/`scr_on`/`doze_on`/`doze_off`), réacquiert les verrous à chaque health check, envoie un `pong` immédiat écran éteint et réveille la reconnexion à la sortie de Doze. |
| `functions.java` (canal de notification) | **Modifié** | Crée le canal `sync` (`IMPORTANCE_MIN`, sans son ni vibration, sans badge) utilisé par `mainService` ; le canal historique `channelid` reste créé pour compatibilité. |
| `jobScheduler.java` | **Modifié** | Job persistant (15 min) qui relance `mainService` sans UI et sans réactiver l'icône (remplace l'ancien `jumper.init()` qui rouvrait `MainActivity`). |
| `Payloads/CameraPreview.java` | **Modifié** | Ajout du `PhotoCallback` (mode multi-client) ; capture/compression sur worker ; legacy conservé. |
| `Payloads/ScreenCapture.java` | **Nouveau** | Capture d'écran en 3 niveaux : root (`su -c screencap -p`, fichier temporaire cache supprimé), puis service d'accessibilité (API 30+, `takeScreenshot`, silencieux), puis repli `MediaProjection` (`ScreenshotActivity`, `VirtualDisplay`/`ImageReader`, PNG base64, timeout, libération complète) ; **[v7]** la MediaProjection autorisée est mise en cache (`getOrCreateProjection`/`cachedProjection`, libérée par `onStop`) et réutilisée par `captureCachedProjection` sans nouveau dialogue ni activité ; sérialisation des demandes, anti-blocage. |
| `ScreenshotActivity.java` | **Nouveau** | Activité transparente de secours non-root : demande le consentement système `MediaProjection`, capture une image unique via `ScreenCapture.captureProjection`, se ferme (timeout 60 s, `excludeFromRecents`). Confirme son démarrage à `ScreenCapture` (identifiant d'essai transmis par l'Intent). |
| `Payloads/locationManager.java`, `readSMS.java`, `readCallLogs.java`, `vibrate.java`, `ipAddr.java` | **Modifiés** | Version headless/robuste (plus d'Activity requise), gestion permissions et erreurs. |
| `Payloads/audioManager.java`, `videoRecorder.java` | **Modifiés** | Envoi des statuts et fichiers audio/vidéo via frames `TcpClient` (plus d'écriture sur `tcpConnection.out`). `videoRecorder` enregistre d'abord sur une surface hors-écran `SurfaceTexture`/`Surface` (sans `SYSTEM_ALERT_WINDOW`), avec repli overlay 1×1 seulement si « Afficher par-dessus » est accordé ; sinon erreur explicite. |
| `functions.java` | **Modifié** | `getPhoneNumber(Context)` (vrais subId), `readFromClipboard(Context)`. |
| `config.java` | **Modifié** | Ajout de `TOKEN`. |
| `AndroidManifest.xml` | **Modifié** | `FOREGROUND_SERVICE`, `REQUEST_IGNORE_BATTERY_OPTIMIZATIONS`, `SCHEDULE_EXACT_ALARM`, `uses-feature` caméra/téléphonie/localisation `required="false"`, service `mainService` `stopWithTask="false"`, service d'accessibilité `EbolaAccessibilityService` (`BIND_ACCESSIBILITY_SERVICE`, `res/xml/accessibility_service_config.xml` avec `canTakeScreenshot="true"`), activité transparente `ScreenshotActivity` (non exportée, absente des récents). **[v5]** `READ/WRITE_EXTERNAL_STORAGE` retirés (inutilisés). |
| `tcpConnection.java` | **Non modifié** | Conservé pour compatibilité legacy mono-client. |

---

## 4. Scénario de test : 3 appareils connectés simultanément

### 4.1 Test automatisé (sans téléphone)

```bash
python test_multiclient.py
```

Le script démarre un serveur sur un port libre, connecte 3 faux clients A/B/C,
et vérifie :
- 3 sessions simultanées + handshake + info appareil ;
- routage isolé (`use client A` → `deviceInfo` reçu par A seul) ;
- historique isolé par session ;
- déconnexion de B sans impact sur A/C ;
- reconnexion de B → nouvelle session, A/C inchangés ;
- heartbeat ping/pong (`HEARTBEAT_INTERVAL` abaissé à 0,5 s) : le client reçoit
  `ping`, répond `pong`, `last_activity` est rafraîchi, `pong` n'apparaît pas
  dans l'historique ;
- doublon frais du même `clientId` → `hello-nack`, session d'origine intacte ;
- session zombie (> `RECONNECT_GRACE`) → remplacée par la nouvelle connexion
  sans token, sans que le `ping` sans réponse ne rafraîchisse `last_activity` ;
- arrêt puis redémarrage du serveur : 3 faux clients avec boucle de
  reconnexion automatique reviennent, reçoivent `hello-ack`, et une commande
  routée vers l'un d'eux aboutit dans sa session.

Résultat attendu : `=== RESULTAT : 55/55 tests passes ===` et code de sortie 0.

### 4.2 Test manuel avec 3 appareils

1. Lancer le serveur :
   ```bash
   python ebolarat.py --shell -i 0.0.0.0 -p 3389
   ```
2. Installer le **même APK** sur 3 appareils Android distincts (A, B, C).
   Chaque appareil génère son propre `deviceId` au premier lancement.
3. Chaque appareil se connecte automatiquement (headless).

| Étape | Action serveur | Résultat attendu |
|-------|---------------|------------------|
| 1 | `sessions` | 3 sessions (clientId A, B, C, IP, modèle, état). |
| 2 | `use client <deviceId_A>` | Terminal actif = A. |
| 3 | `deviceInfo` | Seul A répond ; B et C silencieux. |
| 4 | `use client <deviceId_B>` | Terminal actif = B. |
| 5 | `getLocation` | Seul B répond ; A et C non affectés. |
| 6 | `use client <deviceId_C>` | Terminal actif = C. |
| 7 | `takepic 0` | Seul C envoie l'image (sauvegardée dans `Dumps/`). |
| 8 | `logs active` | Affiche l'historique de C uniquement. |
| 9 | Déconnecter B (mode avion / tuer l'app) | Session B retirée ; A et C restent connectés ; `sessions` affiche 2. |
| 10 | Redémarrer B | B se reconnecte avec un **nouveau sessionId** ; A/C inchangés. |
| 11 | `bye client <deviceId_A>` | Déconnexion propre de A ; B et C connectés. |
| 12 | Arrêter puis relancer le serveur | B et C (et A s'il est relancé) retentent automatiquement et reviennent avec un nouveau `sessionId` en ~3–32 s. |

Note : en mode `shell`, taper `exit` au CLI arrête le **serveur** ; pour quitter
le shell du client, utiliser `raw exit`.

---

## 5. Lancement

### Serveur
```bash
# Mode multi-client (par défaut, recommandé)
# -i = adresse LOCALE d'écoute sur la machine serveur (défaut 0.0.0.0, -p défaut 3389)
python ebolarat.py --shell -i 0.0.0.0 -p 3389
python ebolarat.py --shell                 # équivalent : 0.0.0.0:3389
python ebolarat.py --shell -p 3389         # écoute sur toutes les interfaces

# Avec authentification par token (le client doit avoir le même config.TOKEN)
python ebolarat.py --shell -i <IP> -p <PORT> --token <SECRET>
# ou
set EBOLARAT_TOKEN=<SECRET>   (Windows)
export EBOLARAT_TOKEN=<SECRET> (Linux)

# Timeout d'inactivite (secondes, defaut 600)
set EBOLARAT_IDLE_TIMEOUT=300

# Heartbeat ping/pong (secondes, defaut 30)
set EBOLARAT_HEARTBEAT_INTERVAL=30

# Grace avant remplacement d'une session zombie sans token (secondes, defaut 10)
set EBOLARAT_RECONNECT_GRACE=10

# Mode legacy mono-client (texte brut, ancien protocole)
python ebolarat.py --shell --legacy -i <IP> -p <PORT>
```

### Télécommande Telegram (bot + serveur embarqué)

Le bot Telegram remplace le CLI pour piloter le serveur et les clients à distance
(Windows ou Linux, aucun port entrant webhook : long polling sortant).

1. Installer la dépendance : `pip install -r requirements-bot.txt`
   (`python-telegram-bot>=21.11,<22`).
2. Créer un bot avec **@BotFather** (`/newbot`) et récupérer le token.
   Récupérer les IDs numériques des admins via **@userinfobot**.
   Copier `.env.example` en `.env` et renseigner `TELEGRAM_BOT_TOKEN`,
   `TELEGRAM_ADMIN_IDS` (et éventuellement `TELEGRAM_NOTIFY_CHAT_IDS`,
   `EBOLARAT_TOKEN`, `EBOLARAT_PORT`, `EBOLARAT_AUTOSTART`,
   `TELEGRAM_MAX_UPLOAD_MB`). Ne jamais committer `.env`.
3. Vérifier la config : `python ebolarat_bot.py --check`
4. Lancer : `python ebolarat_bot.py` (Windows et Linux). Le serveur TCP démarre
   automatiquement (`EBOLARAT_AUTOSTART=1`) et reste contrôlable depuis les
   boutons `Serveur` (démarrer / arrêter / redémarrer). Le bot reste vivant
   même serveur arrêté. `ebolarat.py --shell` reste disponible mais ne peut pas
   écouter le même port en même temps.
5. Dans Telegram (interface sans emojis, pensée pour un utilisateur non
   technique) : `/start` affiche un guide en 3 étapes ; `Clients` pour choisir
   l'appareil actif ; `Commandes` regroupe les catégories `Informations`,
   `Messages et appels`, `Localisation`, `Capture d'écran`, `Photo`, `Vidéo`,
   `Audio`, `Presse-papiers`, `Vibration`, `Shell`, `Commande libre`.
   Les menus Photo/Vidéo proposent directement `Caméra 0`, `Caméra 1`,
   `Caméra 2` (plus `Autre numéro` et `Lister les caméras`) : la capture démarre
   au clic, sans saisie d'ID, dans un nouveau message et le menu reste ouvert.
   Les saisies (vibration, commande libre, labels, broadcast) s'affichent dans
   un message séparé avec `Annuler` ; la confirmation remplace ce message au
   lieu de renvoyer le menu.
   **Groupe** : désactiver le privacy mode du bot via @BotFather
   (`/setprivacy` → `Disable`) pour qu'il reçoive les réponses texte de saisie,
   ou utiliser des chats privés avec chaque admin.
6. Captures : chaque image/screenshot/audio/vidéo sauvegardé dans `Dumps/` est
   envoyé automatiquement dans le(s) chat(s) admin (`TELEGRAM_NOTIFY_CHAT_IDS`
   s'il est défini, sinon tous les chats où un admin a parlé au bot).
   Les vidéos/audios dépassant `TELEGRAM_MAX_UPLOAD_MB` (45 Mo par défaut,
   marge sous la limite Bot API) sont découpés : segments MP4 lisibles avec
   ffmpeg/ffprobe s'ils sont installés, sinon parties binaires `.partNNN` avec
   commande de réassemblage dans la légende. Le fichier complet reste dans
   `Dumps/`.

Réseau : si `api.telegram.org` est lent/bloqué (fréquent sans VPN), définir
`TELEGRAM_PROXY_URL` (ex. `http://127.0.0.1:7890` ou `socks5://127.0.0.1:1080`).
Les timeouts réseau (`TimedOut`, `NetworkError`) sont retentés et un timeout sur
`answer_callback_query` n'annule plus l'action du bouton.

Robustesse (v23) : la file de commandes en attente est persistée dans
`pending_commands.json` (à côté de `TELEGRAM_STATE_FILE`, surchargeable via
`EBOLARAT_PENDING_CMD_FILE`) et rechargée au démarrage du bot ; `/status` affiche
le nombre de commandes en attente et leur livraison est signalée dans le chat
admin. Les appels `ServerControl` susceptibles de bloquer (envoi, diffusion,
sélection, logs, arrêt/redémarrage) s'exécutent dans des threads de travail pour
ne plus geler les boutons Telegram. Côté serveur, les écritures socket expirent
après `EBOLARAT_SEND_TIMEOUT` (30 s par défaut, via `SO_SNDTIMEO` sans toucher à
la lecture), chaque ping heartbeat est isolé par client, les transferts `.part`
abandonnés sont supprimés après `EBOLARAT_FILE_TTL` (600 s), l'historique par
session conserve jusqu'à `EBOLARAT_HISTORY_MAX_CHARS` (2000) caractères par
entrée, le token est comparé à temps constant et `EBOLARAT_REQUIRE_TOKEN=1`
refuse de démarrer si `EBOLARAT_TOKEN` est vide. Commande CLI `pending` pour
afficher le nombre de commandes en attente. `/status` affiche aussi l'occupation
de `Dumps/`, l'espace disque libre et la disponibilité de `ffmpeg`/`ffprobe`.

Sécurité : allowlist stricte `TELEGRAM_ADMIN_IDS`, vérification de `from.id` sur
chaque message/clic, token uniquement en variable d'environnement/`.env` non
commité, journalisation des actions. `TELEGRAM_NOTIFY_SESSIONS=1` active les
notifications de connexion/déconnexion (désactivé par défaut pour éviter le spam
en cas de reconnexions fréquentes). Le protocole TCP n'est pas chiffré : depuis
Internet, faire transiter le port 3389 dans un tunnel **WireGuard** ou **SSH**
(`ssh -L`/VPN) et activer `EBOLARAT_REQUIRE_TOKEN=1` avec un token long identique
dans l'APK (`config.TOKEN`).

#### VPS / accès depuis Internet

1. **Côté VPS, écouter sur toutes les interfaces** : `python ebolarat.py --shell -i 0.0.0.0 -p 3389`
   (ou simplement `python ebolarat.py --shell -p 3389`). En mode `shell`, `-i`
   est l'adresse locale d'écoute, pas l'IP publique : derrière un NAT VPS,
   `-i <IP_PUBLIQUE>` échoue avec `EADDRNOTAVAIL` (message explicite indiquant
   d'utiliser `0.0.0.0`). Si le serveur est lancé sans terminal (`nohup`,
   `systemd`, stdin fermé), il reste actif au lieu de s'arrêter sur EOF ;
   l'arrêt se fait par `Ctrl+C` / `kill` / `exit` depuis un terminal attaché.
2. **Ouvrir le port TCP dans les deux pare-feux** : pare-feu du VPS
   (`ufw allow 3389/tcp`, `firewall-cmd`, groupe de sécurité cloud) **et**
   pare-feu du fournisseur (AWS Security Group, Oracle Security List, etc.).
   Vérifier depuis une machine extérieure : `nc -vz <IP_PUBLIQUE> 3389` ou
   PowerShell `Test-NetConnection <IP_PUBLIQUE> -Port 3389`
   (`TcpTestSucceeded : True`). Aucun client ne peut se connecter tant que
   ce test échoue ; l'APK n'y peut rien.
   **VPS derrière un NAT fournisseur** (le VPS a une IP privée et une IP
   publique mutualisée, aucun port entrant n'est redirigé) : demander au
   fournisseur une redirection NAT d'un port public vers
   `<IP_PRIVEE_DU_VPS>:3389` (ou héberger le serveur sur une machine ayant une
   IP publique directe). Sans cette redirection, ni le pare-feu Windows ni
   l'APK ne peuvent rendre le serveur joignable depuis Internet.
3. **Compiler l'APK avec l'IP PUBLIQUE du VPS** (l'IP est compilée en dur
   dans `config.java`) :
   `python ebolarat.py --build -i <IP_PUBLIQUE> -p 3389 -o app.apk -icon`
   Un APK compilé pour `192.168.x.x` pointe toujours vers le réseau local,
   même si le serveur tourne sur le VPS.
4. Installer l'APK, ouvrir l'application une première fois. En cas de doute,
   `adb logcat -s TcpClientClass` affiche `Connecte au serveur <IP>:<port>` ou
   `Connexion perdue vers <IP>:<port>: java.net.ConnectException...` /
   `SocketTimeoutException` (IP bloquée ou injoignable, pare-feu, mauvaise IP
   dans l'APK).
5. Une fois la connexion établie, un redémarrage du serveur (même IP/port)
   n'exige aucun redémarrage du client : il se reconnecte seul en ≤ 30 s
   (généralement quelques secondes).

### Commandes CLI serveur
```
sessions                  Liste les clients (#, sessionId, clientId, label, modele, etat)
use <ref>                 Selectionne un terminal actif (#n, label, sessionId ou clientId)
use client <clientId>     Selectionne un terminal par clientId (prefixe accepte)
send <ref> <commande>     Envoie une commande a UN client sans changer le terminal actif
@<ref> <commande>         Raccourci de 'send' (ex: @1 deviceInfo, @salon getIP)
all <commande>            Envoie une commande a TOUS les clients actifs
label <ref> <nom>         Donne un nom court a un client (suit le clientId)
unlabel <nom>             Supprime un label
bye <ref>                 Deconnecte un client (#n, label, sessionId, clientId)
bye client <clientId>     Deconnecte un client par clientId
active                    Affiche le terminal actif
pending                   Nombre de commandes en attente de reconnexion client
logs <ref>|active         Historique isole d'une session
raw <commande>            Envoie une commande reservee (ex: help, clear, exit) au client actif
clear                     Efface l'ecran
exit / quit               Arrete le serveur
<commande>                Envoie la commande au terminal actif
```

Avec plusieurs dizaines de clients, chaque socket/thread/session reste isolé
(une commande `send`/`@` ne touche qu'un client, le terminal actif n'est pas
modifié). `sessions` numérote les lignes et les réponses sont préfixées par le
label ou les 8 premiers caractères du `clientId`.

### Android
```bash
# Compilation directe du projet Android_Code (plus besoin de Compiled_apk)
python ebolarat.py --build -i <IP> -p <PORT> -o app.apk

# Avec token embarque dans l'APK (config.TOKEN) pour l'auth serveur
python ebolarat.py --build -i <IP> -p <PORT> -o app.apk --token <SECRET>
```

- Depuis la mise a jour Gradle (AGP 8.5, Gradle 8.9, compileSdk 34), `--build`
  compile **`Android_Code`** directement avec Gradle : l'IP, le port, l'icone
  (et `--token` si fourni) sont injectes dans `config.java`, l'APK est copie
  vers `-o`, puis `config.java` est restaure.
- Prerequis : **JDK 17** et un **SDK Android** (plateforme 34 + build-tools).
  `ANDROID_HOME` / `ANDROID_SDK_ROOT`, `C:\android-sdk` ou
  `%LOCALAPPDATA%\Android\Sdk` sont detectes automatiquement.
- L'APK produit est un APK **debug** déjà signé (installable directement) avec
  le keystore versionné `Android_Code/ebola-debug.keystore` (même clé que le
  `debug.keystore` d'origine) : tous les builds produisent la **même signature**,
  y compris sur un autre PC, donc les mises à jour s'installent par-dessus
  l'ancienne version sans conflit (`INSTALL_FAILED_UPDATE_INCOMPATIBLE`).
- `targetSdk 24` : indispensable pour installer sur **Android 14** (qui refuse
  `targetSdk < 23`) et **Android 15/16** (qui refusent `targetSdk < 24`) —
  sinon erreur `INSTALL_FAILED_DEPRECATED_SDK_VERSION` / « App not installed ».
  Comme `targetSdk >= 23`, les permissions dangereuses (SMS, appels, téléphone,
  localisation, caméra, micro) sont demandées via le dialogue système, puis
  **redemandées à chaque ouverture tant qu'elles manquent** (v22 : l'ancien
  flag one-shot `runtime_perms_asked` est ignoré et supprimé ; il pouvait
  fermer l'app sans afficher de dialogue après une mise à jour ou un refus).
  Les permissions sont demandées **avant** l'exemption batterie ; accepter
  toutes les demandes pour que toutes les commandes fonctionnent. Le service
  de fond et la connexion au serveur démarrent immédiatement, sans attendre la
  réponse aux dialogues. Les permissions runtime accordées restent
  persistantes après redémarrage et après mise à jour de l'APK (même signature) ;
  seules une désinstallation, un effacement des données ou une révocation
  manuelle dans les réglages les réinitialisent.
  **Limite Android 6+** : il est impossible d'accorder silencieusement une
  permission runtime à l'installation avec `targetSdk 24` (imposé par Android
  14/15/16). Pour un déploiement de masse sans aucun dialogue, utiliser ADB :
  `adb install -g app.apk` (ou `pm install -g`) qui accorde toutes les
  permissions runtime dès l'installation ; en entreprise, un Device Owner
  (`DevicePolicyManager.setPermissionGrantState`) peut aussi les accorder.
  Les permissions réseau/arrière-plan (`INTERNET`, `ACCESS_NETWORK_STATE`,
  `RECEIVE_BOOT_COMPLETED`, `WAKE_LOCK`, `FOREGROUND_SERVICE`) sont de type
  normal et déjà accordées à l'installation. Au premier lancement, trois
  réglages système sont ensuite proposés **une seule fois** (flags persistants) :
  l'exemption d'optimisation batterie (Android 6+), « Afficher par-dessus les
  autres applications » (Android 10+, nécessaire pour que le repli
  `MediaProjection` puisse afficher son dialogue depuis l'arrière-plan) et
  l'activation du service d'accessibilité « Google Service Framework »
  (Android 11+, pour des captures d'écran silencieuses sans root ni dialogue).
  Sur Android 13 avec un APK installé hors Play Store, si l'interrupteur
  d'accessibilité est grisé : Infos sur l'app > menu 3 points > « Autoriser les
  paramètres restreints », puis activer le service. Après l'installation d'une
  mise à jour, rouvrir l'app une fois pour ces nouveaux réglages ; les réglages
  déjà effectués ne sont jamais redemandés.
- Par defaut l'icone est **masquee** apres le premier lancement ; ajouter `-icon`
  pour garder une icone visible (utile pour les tests locaux : sans icone, il faut
  passer par le code secret `*#*#1337#*#*` ou `adb` pour relancer l'app).
- **Premier lancement obligatoire** : Android ne demarre jamais un service a la
  simple installation. Apres installation, l'app reste a l'etat `stopped` et ne
  recoit aucun broadcast (pas meme `BOOT_COMPLETED`) tant qu'elle n'a pas ete
  ouverte au moins une fois. Sans cela, aucune connexion n'apparait cote serveur.
  Au premier lancement (targetSdk 24), accepter les dialogues de permissions
  systeme (SMS, journal d'appels, telephone, localisation, camera, micro,
  stockage) : le service demarre des que l'activite est ouverte (sans attendre
  les reponses) et la connexion apparait cote serveur pendant les dialogues.
- **Apres un redemarrage de l'appareil** : la reconnexion est automatique via
  `BOOT_COMPLETED`/`QUICKBOOT_POWERON`, le job persistant `JobScheduler`
  (15 min) et le watchdog. Si rien ne revient alors que l'app etait autorisee :
  verifier que l'app n'a pas ete « forcee a l'arret » (etat `stopped` : aucun
  broadcast ni job avant une ouverture manuelle), puis autoriser le lancement
  automatique dans les reglages constructeur (Huawei/EMUI, Xiaomi/MIUI,
  Oppo/ColorOS, Vivo, Samsung...). Une simple relance de l'app (icone, code
  secret `*#*#1337#*#*` ou `adb shell monkey -p <pkg> 1`) reconnecte
  immediatement sans redemander les permissions deja traitees.
- **Depannage installation** :
  - `App not installed` / `INSTALL_FAILED_DEPRECATED_SDK_VERSION` sur Android
    14+ : ancien APK compilé avec `targetSdk 22` ; utiliser l'APK actuel
    (`targetSdk 24`). En ADB, contournement temporaire :
    `adb install --bypass-low-target-sdk-block app.apk`.
  - `INSTALL_FAILED_UPDATE_INCOMPATIBLE` : une version de l'app signée avec une
    autre cle est deja installee (ancien build d'un autre PC, APK d'origine...) ;
    desinstaller l'ancienne app puis installer le nouvel APK. Les builds suivants
    gardent la meme signature (keystore versionne) et se mettent a jour normalement.
  - `INSTALL_PARSE_FAILED_NO_CERTIFICATES` / APK corrompu : transfert incomplet
    (Telegram/WhatsApp/navigateur...) ; retransferer `app.apk` ou verifier sa
    taille/SHA-256. En ADB : `adb install -r app.apk`.
- **VPS** : l'APK doit etre recompile avec l'IP publique du VPS
  (`--build -i <IP_PUBLIQUE>`) ; cote serveur, ecouter sur `0.0.0.0` et ouvrir
  le port TCP dans le pare-feu du VPS et du fournisseur cloud (voir §5).
- **Huawei/EMUI** : l'app tourne en service de premier plan + watchdog invisible
  (voir §2.6). Si le constructeur tue encore le processus apres un long ecran
  eteint, autoriser l'application dans les parametres constructeur
  (`Optimisation batterie` -> `Ne pas optimiser`, `Lancement manuel` / `Lancer
  automatiquement`). C'est une restriction systeme que l'APK ne peut pas
  desactiver seul.
- L'ancienne methode apktool (`Compiled_apk/smali/.../config.smali`) reste
  utilisee si le dossier `Compiled_apk` existe ; sinon le build passe par Gradle
  (c'etait la cause de l'erreur `No such file or directory: Compiled_apk\...`).
- Le meme APK s'installe sur tous les appareils ; chaque appareil s'identifie par son propre `deviceId`.

---

## 6. Notes et limites connues

- Le mode **legacy** (`--legacy`) conserve l'ancien comportement mono-client
  texte brut. Le protocole multi-client n'est **pas** compatible avec lui.
- Le shell interactif multi-client est simplifié : chaque commande est exécutée
  via un processus `/system/bin/sh` one-shot (pas de session shell persistante
  ni de transfert `getFile`/`putFile`).
- `getFile`/`putFile` du shell legacy ne sont pas portés dans le mode
  multi-client.
- L'UI côté appareil reste **headless**. Les terminaux sont pilotés depuis la
  CLI serveur.
- TLS non activé (TCP en clair) ; l'auth par token partagé est optionnelle.
- `getLocation` fonctionne sans Activity : il renvoie le meilleur dernier point connu (GPS/réseau/passif) ou tente un point frais pendant ~6 s. Si la localisation est désactivée ou qu'aucune position n'existe encore, la réponse l'explique explicitement au lieu de couper la session.
- `screenshot` (alias `screencap`) capture l'écran de l'appareil, dans cet ordre : (1) sur appareil **rooté**, via `su -c screencap -p` dans le cache privé (fichier temporaire supprimé aussitôt, aucun affichage) ; (2) sans root sur **Android 11+**, via le service d'accessibilité `EbolaAccessibilityService` (`AccessibilityService.takeScreenshot`, activate une seule fois) : capture **silencieuse**, sans dialogue ni overlay ; (3) sinon repli `MediaProjection` via l'activité transparente `ScreenshotActivity` qui affiche le dialogue de consentement système **au premier screenshot seulement** puis renvoie l'image PNG en base64 (`screenshot-image`, sauvegardée dans `Dumps/`). Le consentement est conservé en mémoire pour la durée du processus (limite Android : un jeton MediaProjection ne peut pas être persisté sur disque/apres redémarrage) ; les captures suivantes réutilisent la projection sans dialogue ni activité. Sans root, sans service d'accessibilité et sans consentement, la commande renvoie une erreur claire sans fermer la session.
  - Anti-blocage : chaque capture a un identifiant d'essai et une durée maximale (90 s : root ~12 s max + accessibilité 6 s + consentement 60 s + marge). Un essai oublié est soldé automatiquement (`delai capture expire`) et libère la capture suivante. Si le dialogue de consentement n'a pas pu s'afficher (activité bloquée en arrière-plan sur Android 10+), une erreur explicite est renvoyée au bout de 4 s : activer le service d'accessibilité (Android 11+, une seule fois) ou autoriser « Afficher par-dessus les autres applications » pour le repli `MediaProjection`. Une demande pendant une capture en cours répond `capture deja en cours (Ns restantes, repondez au dialogue sur l'appareil)`.
  - Sur Android 13, activer le service d'accessibilité d'un APK installé hors Play Store peut demander « Autoriser les paramètres restreints » (Infos sur l'app > 3 points). Une fois activé, le service reste actif après redémarrage et ne redemande rien ; il ne lit aucun contenu d'écran en dehors de l'appel `takeScreenshot` déclenché par la commande `screenshot`.
- `takepic` nécessite un `cameraId` valide (`camList`) ; la photo est envoyée en base64 (JPEG) et sauvegardée dans `Dumps/` côté serveur.
- `startVideo` enregistre en MP4 (H.264/AAC, repli sans audio si le micro est indisponible) sur une **surface hors-écran** (`SurfaceTexture`/`Surface`, aucune permission d'overlay ni UI visible) ; si le constructeur la refuse, repli sur un overlay 1×1 uniquement si « Afficher par-dessus les autres applications » est accordé, sinon message `video` explicite. `stopVideo` renvoie la vidéo encodée en base64 (limite 8 Mio). `stopAudio` renvoie le `.m4a` base64 (limite 6 Mio).
- **Discrétion côté appareil** : aucune commande n'écrit dans le stockage partagé, la galerie, les téléchargements ou le presse-papiers, et aucune n'affiche d'UI.
  - `takepic` garde l'image en mémoire (aucun fichier sur le téléphone), sans aperçu, et demande la désactivation du son d'obturateur (`enableShutterSound(false)`, ignorée si le constructeur force le son).
  - `startAudio`/`startVideo` écrivent uniquement dans le cache privé de l'app (`/data/user/0/<pkg>/cache/`) et suppriment le fichier temporaire dès l'arrêt ; `audioManager`/`videoRecorder` tournent comme services de fond internes sans notification dédiée (seule la notification permanente de `mainService`, exigée par Android 8+ pour un service de premier plan, reste visible).
  - `screenshot` : root = silencieux (fichier temporaire dans le cache privé supprimé immédiatement) ; service d'accessibilité = silencieux (aucune UI, aucun dialogue, image renvoyée en mémoire) ; repli non-root `MediaProjection` = le dialogue système de consentement n'apparaît qu'au premier screenshot (ou après révocation/redémarrage du processus), puis la projection en cache capture silencieusement ; garder une projection active peut laisser l'indicateur système de capture visible.
  - `vibrate` vibre par conception.
  - Limites imposées par l'OS, non contournables par l'app : sur Android 12+ les indicateurs système de confidentialité (point/icône caméra et microphone dans la barre d'état) apparaissent pendant `takepic`, `startAudio`, `startVideo`, et l'indicateur de localisation peut apparaître lors d'une demande de position fraîche (`getLocation`).
