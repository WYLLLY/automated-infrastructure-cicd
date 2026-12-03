# Projet 11 · Livrer une application sans perdre ses données

Le projet montre un cycle d'exploitation complet sur un laboratoire jetable
à **0 € de dépense supplémentaire** : préparer l'infrastructure, produire une
image vérifiable, la promouvoir, détecter une panne et restaurer les données
sans toucher à la source. `prod-sim` signifie « simulation de production »,
pas mise en production.

## Ce qui tourne

```mermaid
flowchart LR
  H["Utilisateur local"] -->|"127.0.0.1"| N["Nginx"]
  N --> A["FastAPI"]
  A --> P[("PostgreSQL : vérité durable")]
  P --> R["Relais outbox"]
  R --> S[("Redis Streams")]
  S --> W["Worker"]
  W --> P
  O["Prometheus et sonde privée"] -.-> A
  O --> G["Grafana, réseau privé"]
  O --> M["Alertmanager"]
  M --> L["Collecteur local borné"]
```

L'API enregistre une commande et son événement dans PostgreSQL. Redis relaie
l'événement ; le worker réserve le stock une seule fois grâce aux contraintes,
aux transactions et au registre des événements traités. On peut perdre Redis
sans perdre la source de vérité. On ne peut pas prétendre restaurer un état
PostgreSQL plus récent que la sauvegarde disponible.

## Les six jalons

| Jalon | Ce qui a été construit et ce qu'il faut regarder |
|---|---|
| M0 · Provenance | Le dépôt reprend un sous-ensemble byte-pour-byte d'un commit public du Projet 10, avec l'accord du propriétaire. Aucune licence ou autorisation de redistribution n'est inventée. |
| M1 · Infrastructure | OpenTofu possède les réseaux et volumes et chiffre son état. Ansible configure Nginx idempotemment. Compose possède le cycle de vie des services. Dev, staging et prod-sim ont des réseaux et volumes distincts. |
| M2 · Qualité | Une construction native par plateforme, puis archivage, SHA-256, vérification des identités, scan Trivy et démarrage HTTP réel après rechargement. Un mauvais checksum, une plateforme différente ou un scan insuffisant bloquent la livraison. |
| M3 · Livraison | Staging doit exécuter l'image attendue et répondre sainement. La promotion exige le SHA exact de l'archive. Si la nouvelle application échoue, l'ancienne revient ; PostgreSQL et Redis ne sont ni recréés ni redémarrés. |
| M4 · Observabilité | Prometheus mesure trafic, erreurs, latence et disponibilité. Grafana et les alertes sont privés. Couper le Redis du staging démontre un vrai 503, une alerte déclenchée et la notification de résolution quand le service revient. |
| M5 · Reprise | Une sauvegarde cohérente au même instant PostgreSQL est restaurée dans un nouveau volume dev. On compare six empreintes de tables et les invariants. La source conserve ses données et n'est jamais la cible de la restauration. |

## Les décisions qui méritent d'être expliquées

- **Construire puis promouvoir, pas reconstruire en production.** Une archive
  a un SHA-256 ; une image a une identité Docker, et son fichier de configuration
  comme son manifeste OCI ont aussi leurs empreintes. Docker avec un magasin
  containerd peut afficher le digest du manifeste comme ID. Ces valeurs ne
  jouent pas le même rôle. Un checksum intact ne rend pas un artefact fiable
  si quelqu'un a pu remplacer à la fois l'archive et le fichier de preuve.
- **L'application et les données ont des cycles de vie différents.** Le
  rollback remet l'ancienne image sans modifier le schéma ni restaurer les
  données. Le jalon interdit volontairement tout SQL différent du schéma
  éprouvé. La restauration, elle, est une opération distincte vers un volume
  neuf ; ni suppression d'une base existante ni saut de version implicite.
- **Tester les scénarios négatifs.** On inverse un octet dans une copie de la
  sauvegarde, on refuse une mauvaise approbation et on met réellement le
  Redis du lab en panne. Un bon test n'est pas seulement une réponse 200.
  Il vérifie ce qui a changé et ce qui n'a pas bougé.
- **Montrer la limite de la preuve.** Le laboratoire a une seule instance
  PostgreSQL, pas de haute disponibilité, pas de sauvegarde hors site et
  pas de restauration à un instant précis via WAL. Ses objectifs locaux ne
  sont pas un SLA. Le scanner ne justifie pas une promesse de sécurité absolue :
  les vulnérabilités non corrigées restent visibles dans les rapports.

## Reproduire sans improviser

1. Prépare une machine Linux dédiée ou une VM jetable, Docker Engine 28+,
   Compose, OpenTofu 1.10.8, Ansible Core 2.19 et Python 3.12+. Choisis le socket
   Unix de **ce** labo, pas le moteur partagé. Vérifie que le port utilisé est
   libre sur la boucle locale.
2. Suis le [guide M1](local-lab.md) pour la trajectoire API → worker → base.
   Puis exécute [la recette M2](release-gate.md) sur la plateforme native.
3. Enchaîne [staging et rollback](promotion-and-rollback.md), puis
   [l'incident privé](incident-runbook.md) sur des instances jetables séparées.
4. La [procédure M5](recovery-runbook.md) explique l'export et la restauration.
   Le test complet crée une commande avant la sauvegarde et une après : la
   première doit réapparaître en dev, la deuxième rester uniquement en staging.
   Une commande encore en attente au moment de la sauvegarde doit repartir
   depuis l'outbox PostgreSQL et être réservée une seule fois dans le dev
   restauré, avec un Redis vide au départ. Le dev doit ensuite accepter
   une nouvelle commande. N'utilise pas de données ou de services réels.

## Bien lire les résultats

La CI définie dans le projet et la commande locale utilisent le même contrôle,
mais aucune exécution GitHub n'est revendiquée pour ce dépôt non publié.
Le code est d'abord testé, relu indépendamment à un SHA exact, puis intégré à
`main` local lorsque les contrôles requis passent. Le journal de publication
doit distinguer les tests réels en VM, les vérifications statiques et les
tentatives qui ont échoué.

Lors d'un contrôle M4 confirmé, l'alerte s'est déclenchée en **8,62 s** et s'est
résolue **7,88 s** après rétablissement du Redis du staging. Ce sont deux
mesures réelles d'un exercice, pas une promesse de temps de réaction. Pour
M5, le RPO décrit l'âge de la dernière donnée récupérable et le RTO le temps
de remise en service. Ce test local vise un RPO d'au plus 60 s et un RTO d'au
plus 120 s et affiche les mesures ; il ne met pas en place une planification
de sauvegardes. Une sauvegarde plus ancienne implique une perte potentielle
plus ancienne. La restauration exige le reçu récent de scan de **l'archive
exacte** de l'application. Pour une sauvegarde plus ancienne, il peut
falloir rescanner cette archive et revérifier son démarrage. Reconstruire
une image du même nom ne remplace pas ce contrôle. La remise à niveau
automatique d'un ancien reçu n'est pas couverte.

En entretien, je présenterais le projet ainsi : « J'ai construit deux chemins
de récupération et je les ai testés sur des pannes réelles du labo. Le
rollback échange les processus mais préserve la base ; la restauration prouve
qu'un nouveau volume peut reprendre un état cohérent. Je peux montrer le
commit, l'image, les contrôles et ce que ces contrôles ne prouvent pas. »
