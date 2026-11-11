# Node.js

Node.js is an open-source, cross-platform JavaScript runtime environment.

For information on using Node.js, see the [Node.js website][].

The Node.js project uses an [open governance model](./GOVERNANCE.md). The
[OpenJS Foundation][] provides support for the project.

Contributors are expected to act in a collaborative manner to move
the project forward. We encourage the constructive exchange of contrary
opinions and compromise. The [TSC](./GOVERNANCE.md#technical-steering-committee)
reserves the right to limit or block contributors who repeatedly act in ways
that discourage, exhaust, or otherwise negatively affect other participants.

**This project has a [Code of Conduct][].**

## Table of contents

* [Support](#support)
* [Release types](#release-types)
  * [Download](#download)
    * [Current and LTS releases](#current-and-lts-releases)
    * [Nightly releases](#nightly-releases)
    * [API documentation](#api-documentation)
  * [Verifying binaries](#verifying-binaries)
* [Building Node.js](#building-nodejs)
* [Security](#security)
* [Contributing to Node.js](#contributing-to-nodejs)
* [Current project team members](#current-project-team-members)
  * [TSC (Technical Steering Committee)](#tsc-technical-steering-committee)
  * [Collaborators](#collaborators)
  * [Triagers](#triagers)
  * [Release keys](#release-keys)
* [License](#license)

## Support

Looking for help? Check out the
[instructions for getting support](.github/SUPPORT.md).

## Release types

* **Current**: Under active development. Code for the Current release is in the
  branch for its major version number (for example,
  [v22.x](https://github.com/nodejs/node/tree/v22.x)). Node.js releases a new
  major version every 6 months, allowing for breaking changes. This happens in
  April and October every year. Releases appearing each October have a support
  life of 8 months. Releases appearing each April convert to LTS (see below)
  each October.
* **LTS**: Releases that receive Long Term Support, with a focus on stability
  and security. Every even-numbered major version will become an LTS release.
  LTS releases receive 12 months of _Active LTS_ support and a further 18 months
  of _Maintenance_. LTS release lines have alphabetically-ordered code names,
  beginning with v4 Argon. There are no breaking changes or feature additions,
  except in some special circumstances.
* **Nightly**: Code from the Current branch built every 24-hours when there are
  changes. Use with caution.

Current and LTS releases follow [semantic versioning](https://semver.org). A
member of the Release Team [signs](#release-keys) each Current and LTS release.
For more information, see the
[Release README](https://github.com/nodejs/Release#readme).

### Download

Binaries, installers, and source tarballs are available at
<https://nodejs.org/en/download/>.

#### Current and LTS releases

<https://nodejs.org/download/release/>

The [latest](https://nodejs.org/download/release/latest/) directory is an
alias for the latest Current release. The latest-_codename_ directory is an
alias for the latest release from an LTS line. For example, the
[latest-hydrogen](https://nodejs.org/download/release/latest-hydrogen/)
directory contains the latest Hydrogen (Node.js 18) release.

#### Nightly releases

<https://nodejs.org/download/nightly/>

Each directory and filename includes the version (e.g., `v22.0.0`),
followed by the UTC date (e.g., `20240424` for April 24, 2024),
and the short commit SHA of the HEAD of the release (e.g., `ddd0a9e494`).
For instance, a full directory name might look like `v22.0.0-nightly20240424ddd0a9e494`.

#### API documentation

Documentation for the latest Current release is at <https://nodejs.org/api/>.
Version-specific documentation is available in each release directory in the
_docs_ subdirectory. Version-specific documentation is also at
<https://nodejs.org/download/docs/>.

### Verifying binaries

Download directories contain a `SHASUMS256.txt.asc` file with SHA checksums for the
files and the releaser PGP signature.

You can get a trusted keyring from nodejs/release-keys, e.g. using `curl`:

```bash
curl -fsLo "/path/to/nodejs-keyring.kbx" "https://github.com/nodejs/release-keys/raw/HEAD/gpg/pubring.kbx"
```

Alternatively, you can import the releaser keys in your default keyring, see
[Release keys](#release-keys) for commands on how to do that.

Then, you can verify the files you've downloaded locally
(if you're using your default keyring, pass `--keyring="${GNUPGHOME:-~/.gnupg}/pubring.kbx"`):

```bash
curl -fsO "https://nodejs.org/dist/${VERSION}/SHASUMS256.txt.asc" \
&& gpgv --keyring="/path/to/nodejs-keyring.kbx" --output SHASUMS256.txt < SHASUMS256.txt.asc \
&& shasum --check SHASUMS256.txt --ignore-missing
```

## Building Node.js

See [BUILDING.md](BUILDING.md) for instructions on how to build Node.js from
source and a list of supported platforms.

## Security

For information on reporting security vulnerabilities in Node.js, see
[SECURITY.md](./SECURITY.md).

## Contributing to Node.js

* [Contributing to the project][]
* [Working Groups][]
* [Strategic initiatives][]
* [Technical values and prioritization][]

## Current project team members

For information about the governance of the Node.js project, see
[GOVERNANCE.md](./GOVERNANCE.md).

<!-- node-core-utils and find-inactive-tsc.mjs depend on the format of the TSC
     list. If the format changes, those utilities need to be tested and
     updated. -->

### TSC (Technical Steering Committee)

#### TSC voting members

<!--lint disable prohibited-strings-->

* [aduh95](https://github.com/aduh95) -
  **Antoine du Hamel** <<<private:email>>> (he/him)
* [anonrig](https://github.com/anonrig) -
  **Yagiz Nizipli** <<<private:email>>> (he/him)
* [benjamingr](https://github.com/benjamingr) -
  **Benjamin Gruenbaum** <<<private:email>>>
* [BridgeAR](https://github.com/BridgeAR) -
  **Ruben Bridgewater** <<<private:email>>> (he/him)
* [gireeshpunathil](https://github.com/gireeshpunathil) -
  **Gireesh Punathil** <<<private:email>>> (he/him)
* [jasnell](https://github.com/jasnell) -
  **James M Snell** <<<private:email>>> (he/him)
* [joyeecheung](https://github.com/joyeecheung) -
  **Joyee Cheung** <<<private:email>>> (she/her)
* [legendecas](https://github.com/legendecas) -
  **Chengzhong Wu** <<<private:email>>> (he/him)
* [marco-ippolito](https://github.com/marco-ippolito) -
  **Marco Ippolito** <<<private:email>>> (he/him)
* [mcollina](https://github.com/mcollina) -
  **Matteo Collina** <<<private:email>>> (he/him)
* [panva](https://github.com/panva) -
  **Filip Skokan** <<<private:email>>> (he/him)
* [RafaelGSS](https://github.com/RafaelGSS) -
  **Rafael Gonzaga** <<<private:email>>> (he/him)
* [RaisinTen](https://github.com/RaisinTen) -
  **Darshan Sen** <<<private:email>>> (he/him)
* [richardlau](https://github.com/richardlau) -
  **Richard Lau** <<<private:email>>>
* [ronag](https://github.com/ronag) -
  **Robert Nagy** <<<private:email>>>
* [ruyadorno](https://github.com/ruyadorno) -
  **Ruy Adorno** <<<private:email>>> (he/him)
* [ShogunPanda](https://github.com/ShogunPanda) -
  **Paolo Insogna** <<<private:email>>> (he/him)
* [tniessen](https://github.com/tniessen) -
  **Tobias Nießen** <<<private:email>>> (he/him)

#### TSC regular members

* [BethGriggs](https://github.com/BethGriggs) -
  **Beth Griggs** <<<private:email>>> (she/her)
* [bnoordhuis](https://github.com/bnoordhuis) -
  **Ben Noordhuis** <<<private:email>>>
* [cjihrig](https://github.com/cjihrig) -
  **Colin Ihrig** <<<private:email>>> (he/him)
* [codebytere](https://github.com/codebytere) -
  **Shelley Vohr** <<<private:email>>> (she/her)
* [GeoffreyBooth](https://github.com/GeoffreyBooth) -
  **Geoffrey Booth** <<<private:email>>> (he/him)
* [MoLow](https://github.com/MoLow) -
  **Moshe Atlow** <<<private:email>>> (he/him)
* [Trott](https://github.com/Trott) -
  **Rich Trott** <<<private:email>>> (he/him)

<details>

<summary>TSC emeriti members</summary>

#### TSC emeriti members

* [addaleax](https://github.com/addaleax) -
  **Anna Henningsen** <<<private:email>>> (she/her)
* [apapirovski](https://github.com/apapirovski) -
  **Anatoli Papirovski** <<<private:email>>> (he/him)
* [ChALkeR](https://github.com/ChALkeR) -
  **Сковорода Никита Андреевич** <<<private:email>>> (he/him)
* [chrisdickinson](https://github.com/chrisdickinson) -
  **Chris Dickinson** <<<private:email>>>
* [danbev](https://github.com/danbev) -
  **Daniel Bevenius** <<<private:email>>> (he/him)
* [danielleadams](https://github.com/danielleadams) -
  **Danielle Adams** <<<private:email>>> (she/her)
* [evanlucas](https://github.com/evanlucas) -
  **Evan Lucas** <<<private:email>>> (he/him)
* [fhinkel](https://github.com/fhinkel) -
  **Franziska Hinkelmann** <<<private:email>>> (she/her)
* [Fishrock123](https://github.com/Fishrock123) -
  **Jeremiah Senkpiel** <<<private:email>>> (he/they)
* [gabrielschulhof](https://github.com/gabrielschulhof) -
  **Gabriel Schulhof** <<<private:email>>>
* [gibfahn](https://github.com/gibfahn) -
  **Gibson Fahnestock** <<<private:email>>> (he/him)
* [indutny](https://github.com/indutny) -
  **Fedor Indutny** <<<private:email>>>
* [isaacs](https://github.com/isaacs) -
  **Isaac Z. Schlueter** <<<private:email>>>
* [joshgav](https://github.com/joshgav) -
  **Josh Gavant** <<<private:email>>>
* [mhdawson](https://github.com/mhdawson) -
  **Michael Dawson** <<<private:email>>> (he/him)
* [mmarchini](https://github.com/mmarchini) -
  **Mary Marchini** <<<private:email>>> (she/her)
* [mscdex](https://github.com/mscdex) -
  **Brian White** <<<private:email>>>
* [MylesBorins](https://github.com/MylesBorins) -
  **Myles Borins** <<<private:email>>> (he/him)
* [nebrius](https://github.com/nebrius) -
  **Bryan Hughes** <<<private:email>>>
* [ofrobots](https://github.com/ofrobots) -
  **Ali Ijaz Sheikh** <<<private:email>>> (he/him)
* [orangemocha](https://github.com/orangemocha) -
  **Alexis Campailla** <<<private:email>>>
* [piscisaureus](https://github.com/piscisaureus) -
  **Bert Belder** <<<private:email>>>
* [rvagg](https://github.com/rvagg) -
  **Rod Vagg** <<<private:email>>>
* [sam-github](https://github.com/sam-github) -
  **Sam Roberts** <<<private:email>>>
* [shigeki](https://github.com/shigeki) -
  **Shigeki Ohtsu** <<<private:email>>> (he/him)
* [targos](https://github.com/targos) -
  **Michaël Zasso** <<<private:email>>> (he/him)
* [thefourtheye](https://github.com/thefourtheye) -
  **Sakthipriyan Vairamani** <<<private:email>>> (he/him)
* [TimothyGu](https://github.com/TimothyGu) -
  **Tiancheng "Timothy" Gu** <<<private:email>>> (he/him)
* [trevnorris](https://github.com/trevnorris) -
  **Trevor Norris** <<<private:email>>>

</details>

<!-- node-core-utils and find-inactive-collaborators.mjs depend on the format
     of the collaborator list. If the format changes, those utilities need to be
     tested and updated. -->

### Collaborators

* [abmusse](https://github.com/abmusse) -
  **Abdirahim Musse** <<<private:email>>>
* [addaleax](https://github.com/addaleax) -
  **Anna Henningsen** <<<private:email>>> (she/her)
* [Aditi-1400](https://github.com/Aditi-1400) -
  **Aditi Singh** <<<private:email>>> (she/her)
* [aduh95](https://github.com/aduh95) -
  **Antoine du Hamel** <<<private:email>>> (he/him) - [Support me](https://github.com/sponsors/aduh95)
* [anonrig](https://github.com/anonrig) -
  **Yagiz Nizipli** <<<private:email>>> (he/him) - [Support me](https://github.com/sponsors/anonrig)
* [araujogui](https://github.com/araujogui) -
  **Guilherme Araújo** <<<private:email>>> (he/him)
* [atlowChemi](https://github.com/atlowChemi) -
  **Chemi Atlow** <<<private:email>>> (he/him)
* [avivkeller](https://github.com/avivkeller) -
  **Aviv Keller** <<<private:email>>> (he/him) - [Support me](https://github.com/sponsors/avivkeller)
* [Ayase-252](https://github.com/Ayase-252) -
  **Qingyu Deng** <<<private:email>>>
* [bengl](https://github.com/bengl) -
  **Bryan English** <<<private:email>>> (he/him)
* [benjamingr](https://github.com/benjamingr) -
  **Benjamin Gruenbaum** <<<private:email>>>
* [BethGriggs](https://github.com/BethGriggs) -
  **Beth Griggs** <<<private:email>>> (she/her)
* [bnb](https://github.com/bnb) -
  **Tierney Cyren** <<<private:email>>> (they/them)
* [bnoordhuis](https://github.com/bnoordhuis) -
  **Ben Noordhuis** <<<private:email>>>
* [BridgeAR](https://github.com/BridgeAR) -
  **Ruben Bridgewater** <<<private:email>>> (he/him)
* [cclauss](https://github.com/cclauss) -
  **Christian Clauss** <<<private:email>>> (he/him)
* [ChALkeR](https://github.com/ChALkeR) -
  **Сковорода Никита Андреевич** <<<private:email>>> (he/him)
* [cjihrig](https://github.com/cjihrig) -
  **Colin Ihrig** <<<private:email>>> (he/him)
* [codebytere](https://github.com/codebytere) -
  **Shelley Vohr** <<<private:email>>> (she/her)
* [cola119](https://github.com/cola119) -
  **Kohei Ueno** <<<private:email>>> (he/him)
* [daeyeon](https://github.com/daeyeon) -
  **Daeyeon Jeong** <<<private:email>>> (he/him)
* [dario-piotrowicz](https://github.com/dario-piotrowicz) -
  **Dario Piotrowicz** <<<private:email>>> (he/him)
* [deokjinkim](https://github.com/deokjinkim) -
  **Deokjin Kim** <<<private:email>>> (he/him)
* [ErickWendel](https://github.com/ErickWendel) -
  **Erick Wendel** <<<private:email>>> (he/him)
* [Ethan-Arrowood](https://github.com/Ethan-Arrowood) -
  **Ethan Arrowood** <<<private:email>>> (he/him)
* [Flarna](https://github.com/Flarna) -
  **Gerhard Stöbich** <<<private:email>>> (he/they)
* [gabrielschulhof](https://github.com/gabrielschulhof) -
  **Gabriel Schulhof** <<<private:email>>>
* [geeksilva97](https://github.com/geeksilva97) -
  **Edy Silva** <<<private:email>>> (he/him)
* [gengjiawen](https://github.com/gengjiawen) -
  **Jiawen Geng** <<<private:email>>>
* [GeoffreyBooth](https://github.com/GeoffreyBooth) -
  **Geoffrey Booth** <<<private:email>>> (he/him)
* [gireeshpunathil](https://github.com/gireeshpunathil) -
  **Gireesh Punathil** <<<private:email>>> (he/him)
* [gurgunday](https://github.com/gurgunday) -
  **Gürgün Dayıoğlu** <<<private:email>>> (he/him)
* [guybedford](https://github.com/guybedford) -
  **Guy Bedford** <<<private:email>>> (he/him)
* [H4ad](https://github.com/H4ad) -
  **Vinícius Lourenço Claro Cardoso** <<<private:email>>> (he/him)
* [HarshithaKP](https://github.com/HarshithaKP) -
  **Harshitha K P** <<<private:email>>> (she/her)
* [himself65](https://github.com/himself65) -
  **Zeyu "Alex" Yang** <<<private:email>>> (he/him)
* [hybrist](https://github.com/hybrist) -
  **Jan Martin** <<<private:email>>> (he/him)
* [IlyasShabi](https://github.com/IlyasShabi) -
  **Ilyas Shabi** <<<private:email>>> (he/him)
* [islandryu](https://github.com/islandryu) -
  **Ryuhei Shima** <<<private:email>>> (he/him)
* [jakecastelli](https://github.com/jakecastelli) -
  **Jake Yuesong Li** <<<private:email>>> (he/him)
* [JakobJingleheimer](https://github.com/JakobJingleheimer) -
  **Jacob Smith** <<<private:email>>> (he/him)
* [jasnell](https://github.com/jasnell) -
  **James M Snell** <<<private:email>>> (he/him)
* [jazelly](https://github.com/jazelly) -
  **Jason Zhang** <<<private:email>>> (he/him)
* [joyeecheung](https://github.com/joyeecheung) -
  **Joyee Cheung** <<<private:email>>> (she/her)
* [juanarbol](https://github.com/juanarbol) -
  **Juan José Arboleda** <<<private:email>>> (he/him)
* [JungMinu](https://github.com/JungMinu) -
  **Minwoo Jung** <<<private:email>>> (he/him)
* [KhafraDev](https://github.com/KhafraDev) -
  **Matthew Aitken** <<<private:email>>> (he/him)
* [legendecas](https://github.com/legendecas) -
  **Chengzhong Wu** <<<private:email>>> (he/him)
* [lemire](https://github.com/lemire) -
  **Daniel Lemire** <<<private:email>>>
* [LiviaMedeiros](https://github.com/LiviaMedeiros) -
  **LiviaMedeiros** <<<private:email>>>
* [ljharb](https://github.com/ljharb) -
  **Jordan Harband** <<<private:email>>>
* [lpinca](https://github.com/lpinca) -
  **Luigi Pinca** <<<private:email>>> (he/him)
* [Lxxyx](https://github.com/Lxxyx) -
  **Zijian Liu** <<<private:email>>> (he/him)
* [marco-ippolito](https://github.com/marco-ippolito) -
  **Marco Ippolito** <<<private:email>>> (he/him) - [Support me](https://github.com/sponsors/marco-ippolito)
* [marsonya](https://github.com/marsonya) -
  **Akhil Marsonya** <<<private:email>>> (he/him)
* [MattiasBuelens](https://github.com/MattiasBuelens) -
  **Mattias Buelens** <<<private:email>>> (he/him)
* [mcollina](https://github.com/mcollina) -
  **Matteo Collina** <<<private:email>>> (he/him) - [Support me](https://github.com/sponsors/mcollina)
* [meixg](https://github.com/meixg) -
  **Xuguang Mei** <<<private:email>>> (he/him)
* [MikeMcC399](https://github.com/MikeMcC399) -
  **Mike McCready** <<66998419+MikeMcC399@users.noreply.github.com>> (he/him)
* [MoLow](https://github.com/MoLow) -
  **Moshe Atlow** <<<private:email>>> (he/him)
* [MrJithil](https://github.com/MrJithil) -
  **Jithil P Ponnan** <<<private:email>>> (he/him)
* [ovflowd](https://github.com/ovflowd) -
  **Claudio Wunder** <<<private:email>>> (he/they)
* [panva](https://github.com/panva) -
  **Filip Skokan** <<<private:email>>> (he/him) - [Support me](https://github.com/sponsors/panva)
* [pimterry](https://github.com/pimterry) -
  **Tim Perry** <<<private:email>>> (he/him)
* [pmarchini](https://github.com/pmarchini) -
  **Pietro Marchini** <<<private:email>>> (he/him)
* [Qard](https://github.com/Qard) -
  **Stephen Belanger** <<<private:email>>> (he/him)
* [RafaelGSS](https://github.com/RafaelGSS) -
  **Rafael Gonzaga** <<<private:email>>> (he/him) - [Support me](https://github.com/sponsors/RafaelGSS)
* [RaisinTen](https://github.com/RaisinTen) -
  **Darshan Sen** <<<private:email>>> (he/him) - [Support me](https://github.com/sponsors/RaisinTen)
* [Renegade334](https://github.com/Renegade334) -
  **René** <<<private:email>>>
* [richardlau](https://github.com/richardlau) -
  **Richard Lau** <<<private:email>>>
* [rluvaton](https://github.com/rluvaton) -
  **Raz Luvaton** <<<private:email>>> (he/him)
* [ronag](https://github.com/ronag) -
  **Robert Nagy** <<<private:email>>>
* [ruyadorno](https://github.com/ruyadorno) -
  **Ruy Adorno** <<<private:email>>> (he/him)
* [santigimeno](https://github.com/santigimeno) -
  **Santiago Gimeno** <<<private:email>>>
* [ShogunPanda](https://github.com/ShogunPanda) -
  **Paolo Insogna** <<<private:email>>> (he/him)
* [srl295](https://github.com/srl295) -
  **Steven R Loomis** <<<private:email>>>
* [StefanStojanovic](https://github.com/StefanStojanovic) -
  **Stefan Stojanovic** <<<private:email>>> (he/him)
* [sxa](https://github.com/sxa) -
  **Stewart X Addison** <<<private:email>>> (he/him)
* [theanarkh](https://github.com/theanarkh) -
  **theanarkh** <<<private:email>>> (he/him)
* [tniessen](https://github.com/tniessen) -
  **Tobias Nießen** <<<private:email>>> (he/him)
* [trivikr](https://github.com/trivikr) -
  **Trivikram Kamat** <<<private:email>>>
* [Trott](https://github.com/Trott) -
  **Rich Trott** <<<private:email>>> (he/him)
* [UlisesGascon](https://github.com/UlisesGascon) -
  **Ulises Gascón** <<<private:email>>> (he/him)
* [vmoroz](https://github.com/vmoroz) -
  **Vladimir Morozov** <<<private:email>>> (he/him)
* [watilde](https://github.com/watilde) -
  **Daijiro Wachi** <<<private:email>>> (he/him)
* [XadillaX](https://github.com/XadillaX) -
  **Khaidi Chu** <<<private:email>>> (he/him)
* [ZYSzys](https://github.com/ZYSzys) -
  **Yongsheng Zhang** <<<private:email>>> (he/him)

<details>

<summary>Emeriti</summary>

<!-- find-inactive-collaborators.mjs depends on the format of the emeriti list.
     If the format changes, those utilities need to be tested and updated. -->

### Collaborator emeriti

* [ak239](https://github.com/ak239) -
  **Aleksei Koziatinskii** <<<private:email>>>
* [andrasq](https://github.com/andrasq) -
  **Andras** <<<private:email>>>
* [AndreasMadsen](https://github.com/AndreasMadsen) -
  **Andreas Madsen** <<<private:email>>> (he/him)
* [AnnaMag](https://github.com/AnnaMag) -
  **Anna M. Kedzierska** <<<private:email>>>
* [antsmartian](https://github.com/antsmartian) -
  **Anto Aravinth** <<<private:email>>> (he/him)
* [apapirovski](https://github.com/apapirovski) -
  **Anatoli Papirovski** <<<private:email>>> (he/him)
* [aqrln](https://github.com/aqrln) -
  **Alexey Orlenko** <<<private:email>>> (he/him)
* [AshCripps](https://github.com/AshCripps) -
  **Ash Cripps** <<<private:email>>>
* [bcoe](https://github.com/bcoe) -
  **Ben Coe** <<<private:email>>> (he/him)
* [bmeck](https://github.com/bmeck) -
  **Bradley Farias** <<<private:email>>>
* [bmeurer](https://github.com/bmeurer) -
  **Benedikt Meurer** <<<private:email>>>
* [boneskull](https://github.com/boneskull) -
  **Christopher Hiller** <<<private:email>>> (he/him)
* [brendanashworth](https://github.com/brendanashworth) -
  **Brendan Ashworth** <<<private:email>>>
* [bzoz](https://github.com/bzoz) -
  **Bartosz Sosnowski** <<<private:email>>>
* [calvinmetcalf](https://github.com/calvinmetcalf) -
  **Calvin Metcalf** <<<private:email>>>
* [chrisdickinson](https://github.com/chrisdickinson) -
  **Chris Dickinson** <<<private:email>>>
* [claudiorodriguez](https://github.com/claudiorodriguez) -
  **Claudio Rodriguez** <<<private:email>>>
* [danbev](https://github.com/danbev) -
  **Daniel Bevenius** <<<private:email>>> (he/him)
* [danielleadams](https://github.com/danielleadams) -
  **Danielle Adams** <<<private:email>>> (she/her)
* [DavidCai1111](https://github.com/DavidCai1111) -
  **David Cai** <<<private:email>>> (he/him)
* [davisjam](https://github.com/davisjam) -
  **Jamie Davis** <<<private:email>>> (he/him)
* [debadree25](https://github.com/debadree25) -
  **Debadree Chatterjee** <<<private:email>>> (he/him)
* [devnexen](https://github.com/devnexen) -
  **David Carlier** <<<private:email>>>
* [devsnek](https://github.com/devsnek) -
  **Gus Caplan** <<<private:email>>> (they/them)
* [digitalinfinity](https://github.com/digitalinfinity) -
  **Hitesh Kanwathirtha** <<<private:email>>> (he/him)
* [dmabupt](https://github.com/dmabupt) -
  **Xu Meng** <<<private:email>>> (he/him)
* [dnlup](https://github.com/dnlup) -
  **dnlup** <<<private:email>>>
* [edsadr](https://github.com/edsadr) -
  **Adrian Estrada** <<<private:email>>> (he/him)
* [eljefedelrodeodeljefe](https://github.com/eljefedelrodeodeljefe) -
  **Robert Jefe Lindstaedt** <<<private:email>>>
* [estliberitas](https://github.com/estliberitas) -
  **Alexander Makarenko** <<<private:email>>>
* [eugeneo](https://github.com/eugeneo) -
  **Eugene Ostroukhov** <<<private:email>>>
* [evanlucas](https://github.com/evanlucas) -
  **Evan Lucas** <<<private:email>>> (he/him)
* [F3n67u](https://github.com/F3n67u) -
  **Feng Yu** <<<private:email>>> (he/him)
* [fhinkel](https://github.com/fhinkel) -
  **Franziska Hinkelmann** <<<private:email>>> (she/her)
* [firedfox](https://github.com/firedfox) -
  **Daniel Wang** <<<private:email>>>
* [Fishrock123](https://github.com/Fishrock123) -
  **Jeremiah Senkpiel** <<<private:email>>> (he/they)
* [gdams](https://github.com/gdams) -
  **George Adams** <<<private:email>>> (he/him)
* [geek](https://github.com/geek) -
  **Wyatt Preul** <<<private:email>>>
* [gibfahn](https://github.com/gibfahn) -
  **Gibson Fahnestock** <<<private:email>>> (he/him)
* [glentiki](https://github.com/glentiki) -
  **Glen Keane** <<<private:email>>> (he/him)
* [hashseed](https://github.com/hashseed) -
  **Yang Guo** <<<private:email>>> (he/him)
* [hiroppy](https://github.com/hiroppy) -
  **Yuta Hiroto** <<<private:email>>> (he/him)
* [iansu](https://github.com/iansu) -
  **Ian Sutherland** <<<private:email>>>
* [iarna](https://github.com/iarna) -
  **Rebecca Turner** <<<private:email>>>
* [imran-iq](https://github.com/imran-iq) -
  **Imran Iqbal** <<<private:email>>>
* [imyller](https://github.com/imyller) -
  **Ilkka Myller** <<<private:email>>>
* [indutny](https://github.com/indutny) -
  **Fedor Indutny** <<<private:email>>>
* [isaacs](https://github.com/isaacs) -
  **Isaac Z. Schlueter** <<<private:email>>>
* [italoacasas](https://github.com/italoacasas) -
  **Italo A. Casas** <<<private:email>>> (he/him)
* [JacksonTian](https://github.com/JacksonTian) -
  **Jackson Tian** <<<private:email>>>
* [jasongin](https://github.com/jasongin) -
  **Jason Ginchereau** <<<private:email>>>
* [jbergstroem](https://github.com/jbergstroem) -
  **Johan Bergström** <<<private:email>>>
* [jdalton](https://github.com/jdalton) -
  **John-David Dalton** <<<private:email>>>
* [jhamhader](https://github.com/jhamhader) -
  **Yuval Brik** <<<private:email>>>
* [joaocgreis](https://github.com/joaocgreis) -
  **João Reis** <<<private:email>>>
* [joesepi](https://github.com/joesepi) -
  **Joe Sepi** <<<private:email>>> (he/him)
* [JonasBa](https://github.com/JonasBa) -
  **Jonas Badalic** <<<private:email>>> (he/him)
* [joshgav](https://github.com/joshgav) -
  **Josh Gavant** <<<private:email>>>
* [julianduque](https://github.com/julianduque) -
  **Julian Duque** <<<private:email>>> (he/him)
* [kfarnung](https://github.com/kfarnung) -
  **Kyle Farnung** <<<private:email>>> (he/him)
* [kunalspathak](https://github.com/kunalspathak) -
  **Kunal Pathak** <<<private:email>>>
* [kuriyosh](https://github.com/kuriyosh) -
  **Yoshiki Kurihara** <<<private:email>>> (he/him)
* [kvakil](https://github.com/kvakil) -
  **Keyhan Vakil** <<<private:email>>>
* [lance](https://github.com/lance) -
  **Lance Ball** <<<private:email>>> (he/him)
* [Leko](https://github.com/Leko) -
  **Shingo Inoue** <<<private:email>>> (he/him)
* [Linkgoron](https://github.com/Linkgoron) -
  **Nitzan Uziely** <<<private:email>>>
* [lucamaraschi](https://github.com/lucamaraschi) -
  **Luca Maraschi** <<<private:email>>> (he/him)
* [lukekarrys](https://github.com/lukekarrys) -
  **Luke Karrys** <<<private:email>>> (he/him)
* [lundibundi](https://github.com/lundibundi) -
  **Denys Otrishko** <<<private:email>>> (he/him)
* [lxe](https://github.com/lxe) -
  **Aleksey Smolenchuk** <<<private:email>>>
* [maclover7](https://github.com/maclover7) -
  **Jon Moss** <<<private:email>>> (he/him)
* [mafintosh](https://github.com/mafintosh) -
  **Mathias Buus** <<<private:email>>> (he/him)
* [matthewloring](https://github.com/matthewloring) -
  **Matthew Loring** <<<private:email>>>
* [Mesteery](https://github.com/Mesteery) -
  **Mestery** <<<private:email>>> (he/him)
* [mhdawson](https://github.com/mhdawson) -
  **Michael Dawson** <<<private:email>>> (he/him)
* [micnic](https://github.com/micnic) -
  **Nicu Micleușanu** <<<private:email>>> (he/him)
* [mikeal](https://github.com/mikeal) -
  **Mikeal Rogers** <<<private:email>>>
* [miladfarca](https://github.com/miladfarca) -
  **Milad Fa** <<<private:email>>> (he/him)
* [mildsunrise](https://github.com/mildsunrise) -
  **Alba Mendez** <<<private:email>>> (she/her)
* [misterdjules](https://github.com/misterdjules) -
  **Julien Gilli** <<<private:email>>>
* [mmarchini](https://github.com/mmarchini) -
  **Mary Marchini** <<<private:email>>> (she/her)
* [monsanto](https://github.com/monsanto) -
  **Christopher Monsanto** <<<private:email>>>
* [MoonBall](https://github.com/MoonBall) -
  **Chen Gang** <<<private:email>>>
* [mscdex](https://github.com/mscdex) -
  **Brian White** <<<private:email>>>
* [MylesBorins](https://github.com/MylesBorins) -
  **Myles Borins** <<<private:email>>> (he/him)
* [not-an-aardvark](https://github.com/not-an-aardvark) -
  **Teddy Katz** <<<private:email>>> (he/him)
* [ofrobots](https://github.com/ofrobots) -
  **Ali Ijaz Sheikh** <<<private:email>>> (he/him)
* [Olegas](https://github.com/Olegas) -
  **Oleg Elifantiev** <<<private:email>>>
* [orangemocha](https://github.com/orangemocha) -
  **Alexis Campailla** <<<private:email>>>
* [othiym23](https://github.com/othiym23) -
  **Forrest L Norvell** <<<private:email>>> (they/them/themself)
* [oyyd](https://github.com/oyyd) -
  **Ouyang Yadong** <<<private:email>>> (he/him)
* [petkaantonov](https://github.com/petkaantonov) -
  **Petka Antonov** <<<private:email>>>
* [phillipj](https://github.com/phillipj) -
  **Phillip Johnsen** <<<private:email>>>
* [piscisaureus](https://github.com/piscisaureus) -
  **Bert Belder** <<<private:email>>>
* [pmq20](https://github.com/pmq20) -
  **Minqi Pan** <<<private:email>>>
* [PoojaDurgad](https://github.com/PoojaDurgad) -
  **Pooja D P** <<<private:email>>> (she/her)
* [princejwesley](https://github.com/princejwesley) -
  **Prince John Wesley** <<<private:email>>>
* [psmarshall](https://github.com/psmarshall) -
  **Peter Marshall** <<<private:email>>> (he/him)
* [puskin](https://github.com/puskin) -
  **Giovanni Bucci** <<<private:email>>> (he/him)
* [puzpuzpuz](https://github.com/puzpuzpuz) -
  **Andrey Pechkurov** <<<private:email>>> (he/him)
* [refack](https://github.com/refack) -
  **Refael Ackermann (רפאל פלחי)** <<<private:email>>> (he/him/הוא/אתה)
* [rexagod](https://github.com/rexagod) -
  **Pranshu Srivastava** <<<private:email>>> (he/him)
* [rickyes](https://github.com/rickyes) -
  **Ricky Zhou** <<<private:email>>> (he/him)
* [rlidwka](https://github.com/rlidwka) -
  **Alex Kocharin** <<<private:email>>>
* [rmg](https://github.com/rmg) -
  **Ryan Graham** <<<private:email>>>
* [robertkowalski](https://github.com/robertkowalski) -
  **Robert Kowalski** <<<private:email>>>
* [romankl](https://github.com/romankl) -
  **Roman Klauke** <<<private:email>>>
* [ronkorving](https://github.com/ronkorving) -
  **Ron Korving** <<<private:email>>>
* [RReverser](https://github.com/RReverser) -
  **Ingvar Stepanyan** <<<private:email>>>
* [rubys](https://github.com/rubys) -
  **Sam Ruby** <<<private:email>>>
* [rvagg](https://github.com/rvagg) -
  **Rod Vagg** <<<private:email>>>
* [ryzokuken](https://github.com/ryzokuken) -
  **Ujjwal Sharma** <<<private:email>>> (he/him)
* [saghul](https://github.com/saghul) -
  **Saúl Ibarra Corretgé** <<<private:email>>>
* [sam-github](https://github.com/sam-github) -
  **Sam Roberts** <<<private:email>>>
* [sebdeckers](https://github.com/sebdeckers) -
  **Sebastiaan Deckers** <<<private:email>>>
* [seishun](https://github.com/seishun) -
  **Nikolai Vavilov** <<<private:email>>>
* [shigeki](https://github.com/shigeki) -
  **Shigeki Ohtsu** <<<private:email>>> (he/him)
* [shisama](https://github.com/shisama) -
  **Masashi Hirano** <<<private:email>>> (he/him)
* [silverwind](https://github.com/silverwind) -
  **Roman Reiss** <<<private:email>>>
* [starkwang](https://github.com/starkwang) -
  **Weijia Wang** <<<private:email>>>
* [stefanmb](https://github.com/stefanmb) -
  **Stefan Budeanu** <<<private:email>>>
* [targos](https://github.com/targos) -
  **Michaël Zasso** <<<private:email>>> (he/him)
* [tellnes](https://github.com/tellnes) -
  **Christian Tellnes** <<<private:email>>>
* [thefourtheye](https://github.com/thefourtheye) -
  **Sakthipriyan Vairamani** <<<private:email>>> (he/him)
* [thlorenz](https://github.com/thlorenz) -
  **Thorsten Lorenz** <<<private:email>>>
* [TimothyGu](https://github.com/TimothyGu) -
  **Tiancheng "Timothy" Gu** <<<private:email>>> (he/him)
* [trevnorris](https://github.com/trevnorris) -
  **Trevor Norris** <<<private:email>>>
* [tunniclm](https://github.com/tunniclm) -
  **Mike Tunnicliffe** <<<private:email>>>
* [vdeturckheim](https://github.com/vdeturckheim) -
  **Vladimir de Turckheim** <<<private:email>>> (he/him)
* [vkurchatkin](https://github.com/vkurchatkin) -
  **Vladimir Kurchatkin** <<<private:email>>>
* [VoltrexKeyva](https://github.com/VoltrexKeyva) -
  **Mohammed Keyvanzadeh** <<<private:email>>> (he/him)
* [vsemozhetbyt](https://github.com/vsemozhetbyt) -
  **Vse Mozhet Byt** <<<private:email>>> (he/him)
* [watson](https://github.com/watson) -
  **Thomas Watson** <<<private:email>>>
* [whitlockjc](https://github.com/whitlockjc) -
  **Jeremy Whitlock** <<<private:email>>>
* [yashLadha](https://github.com/yashLadha) -
  **Yash Ladha** <<<private:email>>> (he/him)
* [yhwang](https://github.com/yhwang) -
  **Yihong Wang** <<<private:email>>>
* [yorkie](https://github.com/yorkie) -
  **Yorkie Liu** <<<private:email>>>
* [yosuke-furukawa](https://github.com/yosuke-furukawa) -
  **Yosuke Furukawa** <<<private:email>>>
* [zcbenz](https://github.com/zcbenz) -
  **Cheng Zhao** <<<private:email>>> (he/him)

</details>

<!--lint enable prohibited-strings-->

Collaborators follow the [Collaborator Guide](./doc/contributing/collaborator-guide.md) in
maintaining the Node.js project.

### Triagers

* [1ilsang](https://github.com/1ilsang) -
  **Sangchul Lee** <<<private:email>>> (he/him)
* [bjohansebas](https://github.com/bjohansebas) -
  **Sebastian Beltran** <<<private:email>>>
* [bmuenzenmeyer](https://github.com/bmuenzenmeyer) -
  **Brian Muenzenmeyer** <<<private:email>>> (he/him)
* [efekrskl](https://github.com/efekrskl) -
  **Efe Karasakal** <<<private:email>>> (he/him)
* [gireeshpunathil](https://github.com/gireeshpunathil) -
  **Gireesh Punathil** <<<private:email>>> (he/him)
* [haramj](https://github.com/haramj) -
  **Haram Jeong** <<<private:email>>>
* [HBSPS](https://github.com/HBSPS) -
  **Wiyeong Seo** <<<private:email>>>
* [iam-frankqiu](https://github.com/iam-frankqiu) -
  **Frank Qiu** <<<private:email>>> (he/him)
* [inoway46](https://github.com/inoway46) -
  **Yuya Inoue** <<<private:email>>> (he/him)
* [milesguicent](https://github.com/milesguicent) -
  **Miles Guicent** <<<private:email>>> (he/him)
* [preveen-stack](https://github.com/preveen-stack) -
  **Preveen Padmanabhan** <<<private:email>>> (he/him)

Triagers follow the [Triage Guide](./doc/contributing/issues.md#triaging-a-bug-report) when
responding to new issues.

### Release keys

Primary GPG keys for Node.js Releasers (some Releasers sign with subkeys):

* **Antoine du Hamel** <<<private:email>>>
  `5BE8A3F6C8A5C01D106C0AD820B1A390B168D356`
* **Juan José Arboleda** <<<private:email>>>
  `DD792F5973C6DE52C432CBDAC77ABFA00DDBF2B7`
* **Marco Ippolito** <<<private:email>>>
  `CC68F5A3106FF448322E48ED27F5E38D5B0A215F`
* **Rafael Gonzaga** <<<private:email>>>
  `890C08DB8579162FEE0DF9DB8BEAB4DFCF555EF4`
* **Richard Lau** <<<private:email>>>
  `C82FA3AE1CBEDC6BE46B9360C43CEC45C17AB93C`
* **Ruy Adorno** <<<private:email>>>
  `108F52B48DB57BB0CC439B2997B01419BD92F80A`
* **Stewart X Addison** <<<private:email>>>
  `655F3B5C1FB3FA8D1A0CA6BDE4A7D232B936D2FD`
* **Ulises Gascón** <<<private:email>>>
  `A363A499291CBBC940DD62E41F10027AF002F8B0`

You can use the keyring the project maintains at
<https://github.com/nodejs/release-keys/raw/refs/heads/main/gpg-only-active-keys/pubring.kbx>.
Alternatively, you can import them from a public key server. Have in mind that
the project cannot guarantee the availability of the server nor the keys on
that server.

```bash
gpg --keyserver hkps://keys.openpgp.org --recv-keys 5BE8A3F6C8A5C01D106C0AD820B1A390B168D356 # Antoine du Hamel
gpg --keyserver hkps://keys.openpgp.org --recv-keys DD792F5973C6DE52C432CBDAC77ABFA00DDBF2B7 # Juan José Arboleda
gpg --keyserver hkps://keys.openpgp.org --recv-keys CC68F5A3106FF448322E48ED27F5E38D5B0A215F # Marco Ippolito
gpg --keyserver hkps://keys.openpgp.org --recv-keys 890C08DB8579162FEE0DF9DB8BEAB4DFCF555EF4 # Rafael Gonzaga
gpg --keyserver hkps://keys.openpgp.org --recv-keys C82FA3AE1CBEDC6BE46B9360C43CEC45C17AB93C # Richard Lau
gpg --keyserver hkps://keys.openpgp.org --recv-keys 108F52B48DB57BB0CC439B2997B01419BD92F80A # Ruy Adorno
gpg --keyserver hkps://keys.openpgp.org --recv-keys 655F3B5C1FB3FA8D1A0CA6BDE4A7D232B936D2FD # Stewart X Addison
gpg --keyserver hkps://keys.openpgp.org --recv-keys A363A499291CBBC940DD62E41F10027AF002F8B0 # Ulises Gascón
```

See [Verifying binaries](#verifying-binaries) for how to use these keys to
verify a downloaded file.

<details>

<summary>Other keys used to sign some previous releases</summary>

* **Antoine du Hamel** <<<private:email>>>
  `C0D6248439F1D5604AAFFB4021D900FFDB233756`
* **Beth Griggs** <<<private:email>>>
  `4ED778F539E3634C779C87C6D7062848A1AB005C`
* **Bryan English** <<<private:email>>>
  `141F07595B7B3FFE74309A937405533BE57C7D57`
* **Chris Dickinson** <<<private:email>>>
  `9554F04D7259F04124DE6B476D5A82AC7E37093B`
* **Colin Ihrig** <<<private:email>>>
  `94AE36675C464D64BAFA68DD7434390BDBE9B9C5`
* **Danielle Adams** <<<private:email>>>
  `1C050899334244A8AF75E53792EF661D867B9DFA`
  `74F12602B6F1C4E913FAA37AD3A89613643B6201`
* **Evan Lucas** <<<private:email>>>
  `B9AE9905FFD7803F25714661B63B535A4C206CA9`
* **Gibson Fahnestock** <<<private:email>>>
  `77984A986EBC2AA786BC0F66B01FBB92821C587A`
* **Isaac Z. Schlueter** <<<private:email>>>
  `93C7E9E91B49E432C2F75674B0A78B0A6C481CF6`
* **Italo A. Casas** <<<private:email>>>
  `56730D5401028683275BD23C23EFEFE93C4CFFFE`
* **James M Snell** <<<private:email>>>
  `71DCFD284A79C3B38668286BC97EC7A07EDE3FC1`
* **Jeremiah Senkpiel** <<<private:email>>>
  `FD3A5288F042B6850C66B31F09FE44734EB7990E`
* **Juan José Arboleda** <<<private:email>>>
  `61FC681DFB92A079F1685E77973F295594EC4689`
* **Julien Gilli** <<<private:email>>>
  `114F43EE0176B71C7BC219DD50A3051F888C628D`
* **Michaël Zasso** <<<private:email>>>
  `8FCCA13FEF1D0C2E91008E09770F7A9A5AE15600`
* **Myles Borins** <<<private:email>>>
  `C4F0DFFF4E8C1A8236409D08E73BC641CC11F4C8`
* **Rod Vagg** <<<private:email>>>
  `DD8F2338BAE7501E3DD5AC78C273792F7D83545D`
* **Ruben Bridgewater** <<<private:email>>>
  `A48C2BEE680E841632CD4E44F07496B3EB3C1762`
* **Shelley Vohr** <<<private:email>>>
  `B9E2F5981AA6E0CD28160D9FF13993A75599653C`
* **Timothy J Fontaine** <<<private:email>>>
  `7937DFD2AB06298B2293C3187D33FF9D0246406D`

The project maintains a keyring able to verify all past releases of Node.js at
<https://github.com/nodejs/release-keys/raw/refs/heads/main/gpg/pubring.kbx>.

</details>

### Security release stewards

When possible, the commitment to take slots in the
security release steward rotation is made by companies in order
to ensure individuals who act as security stewards have the
support and recognition from their employer to be able to
prioritize security releases. Security release stewards manage security
releases on a rotation basis as outlined in the
[security release process](./doc/contributing/security-release-process.md).

* [Datadog](https://www.datadoghq.com/)
  * [bengl](https://github.com/bengl) -
    **Bryan English** <<<private:email>>> (he/him)
* [HeroDevs](https://www.herodevs.com/)
  * [juanarbol](https://github.com/juanarbol) - OpenJS Slack handle: `juanarbol`
    **Juan José Arboleda** <<<private:email>>> (he/him)
  * [marco-ippolito](https://github.com/marco-ippolito) - OpenJS Slack handle: `Marco Ippolito`
    **Marco Ippolito** <<<private:email>>> (he/him)
* [NodeSource](https://nodesource.com/)
  * [RafaelGSS](https://github.com/RafaelGSS) - OpenJS Slack handle: `RafaelGSS`
    **Rafael Gonzaga** <<<private:email>>> (he/him)
* [Platformatic](https://platformatic.dev/)
  * [mcollina](https://github.com/mcollina) - OpenJS Slack handle: `mcollina`
    **Matteo Collina** <<<private:email>>> (he/him)
* [Red Hat](https://redhat.com) / [IBM](https://ibm.com)
  * [BethGriggs](https://github.com/BethGriggs) -
    **Beth Griggs** <<<private:email>>> (she/her)
  * [sxa](https://github.com/sxa) -
    **Stewart X Addison** <<<private:email>>> (he/him)

## License

Node.js is licensed under the [MIT License](https://opensource.org/licenses/MIT).

This project also depends on external libraries that may use different open-source
licenses. For a complete list of included licenses, please see the
[LICENSE](https://github.com/nodejs/node/blob/main/LICENSE) file.

If you are contributing documentation or source changes, please ensure your
additions comply with the project’s license guidelines.

[Code of Conduct]: https://github.com/nodejs/admin/blob/HEAD/CODE_OF_CONDUCT.md
[Contributing to the project]: CONTRIBUTING.md
[Node.js website]: https://nodejs.org/
[OpenJS Foundation]: https://openjsf.org/
[Strategic initiatives]: doc/contributing/strategic-initiatives.md
[Technical values and prioritization]: doc/contributing/technical-values.md
[Working Groups]: https://github.com/nodejs/TSC/blob/HEAD/WORKING_GROUPS.md
