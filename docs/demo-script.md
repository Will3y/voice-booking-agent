# Script de démo (2 minutes)

Ce que je dis et ce que je montre pendant l'enregistrement. Le texte entre
guillemets est dit à voix haute ; le reste décrit l'écran.

## Avant d'enregistrer

- Ouvrir la page de démo une première fois : le service s'endort quand personne
  ne l'utilise, et le premier appel après une pause met 5 secondes à répondre.
- Ouvrir l'agenda de test dans un deuxième onglet, sur la semaine suivante.
- Ouvrir `docs/evaluation.md` sur GitHub dans un troisième onglet.
- Utiliser des coordonnées fictives (celles ci-dessous), jamais les miennes :
  la vidéo est publique.
- Faire un appel d'essai. Un appel complet dure plus longtemps que la place
  prévue ici : la partie « coordonnées » est coupée au montage (voir plus bas).

## Déroulé

### 0:00 à 0:15 · Le problème

Écran : la page de démo.

> « Je suis installateur à mon compte. Quand je suis chez un client, je ne peux
> pas décrocher, et un appel manqué, c'est souvent un rendez-vous perdu.
> J'ai donc construit un agent vocal qui répond à ma place et qui réserve
> directement dans mon agenda. »

### 0:15 à 1:15 · Un appel en direct

Écran : la page de démo, clic sur « Démarrer un appel ».

Ce que je dis à l'agent, dans l'ordre :

| L'agent demande | Je réponds |
|---|---|
| Ce qu'il peut faire pour moi | « Bonjour, je voudrais un rendez-vous pour une installation simple. » |
| Le code postal | « 77240. » |
| Une préférence de jour | « Non, le premier créneau disponible. » |
| Lequel des créneaux proposés | « Le premier. » |
| Mon nom | « Claire Martin. » |
| L'adresse | « 12 rue des Lilas, à Cesson. » |
| Le numéro de téléphone | « 06 12 34 56 78. » |
| Si le numéro répété est le bon | « Oui. » |
| S'il confirme le rendez-vous | « Oui, confirmez. » |
| S'il y a autre chose | « Non merci, au revoir. » |

Montage : garder le début (demande, code postal, créneaux proposés), couper
pendant le nom et l'adresse, reprendre au moment où l'agent répète le numéro de
téléphone, et garder le récapitulatif et la confirmation en entier.

Pendant la coupe, en voix off :

> « Il vérifie que l'adresse est dans ma zone, il lit mes vraies disponibilités,
> et il ne propose que des créneaux qui tiennent compte de la durée de
> l'intervention et du temps de trajet. »

Juste avant le récapitulatif, en voix off :

> « Il relit tout, et il ne réserve rien sans un oui clair. »

### 1:15 à 1:30 · Le résultat dans l'agenda

Écran : l'agenda de test, le rendez-vous vient d'apparaître. Ouvrir
l'événement : nom, téléphone, adresse, type d'intervention.

> « Le rendez-vous est dans Google Agenda, avec toutes les informations.
> Juste avant de l'écrire, le serveur a revérifié que le créneau était
> toujours libre. »

### 1:30 à 1:52 · Comment je sais qu'il se comporte bien

Écran : le tableau de synthèse de `docs/evaluation.md`, puis une transcription
dépliée.

> « Un agent vocal, ça ne se teste pas à la main. J'ai écrit onze scénarios
> d'appel : hors zone, agenda plein, appelant confus, numéro corrigé, créneau
> pris entre-temps. Un appelant simulé les rejoue contre l'agent, et chaque
> appel est jugé sur des critères précis. La première mesure donnait six
> scénarios réussis sur dix. Elle a révélé trois défauts, par exemple une
> réservation faite après un simple "merci, au revoir". Après correction :
> trente-deux appels réussis sur trente-trois. »

### 1:52 à 2:00 · Conclusion

Écran : le haut du README sur GitHub.

> « Le code, les scénarios et les rapports sont sur GitHub. C'est du Python
> avec FastAPI, ElevenLabs et Google Agenda, déployé sur Cloud Run. »

## Après l'enregistrement

Supprimer le rendez-vous de test : rappeler l'agent et dire « Je voudrais
annuler mon rendez-vous », avec le même numéro. C'est aussi une deuxième
séquence possible si la vidéo peut durer plus longtemps.

## Deux captures à faire pour Malt

- L'agenda de test avec le rendez-vous créé, événement ouvert.
- Le tableau de synthèse du rapport d'évaluation.
