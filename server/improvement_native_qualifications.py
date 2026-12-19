"""Which exact native Claude profiles have passed qualification, and the proof for each.

A profile counts as qualified only for the precise combination it was tested with: platform,
Claude CLI version and binary hash, SDK version, role profile name and the hash of every profile
source file. Change any one of them and the entry no longer applies. Each value is the SHA-256 of
the evidence file kept with that release.

This module is the registry itself, so it is left out of the profile hash on purpose (otherwise
the hash would have to contain itself). Nothing at runtime, whether settings, HTTP or a model,
can add an entry: one is written here by hand after the black-box run passes. Old receipts stay
readable after their entry stops matching.
"""

from __future__ import annotations

import re

# Full release closures that a person has reviewed, keyed like QUALIFIED_PROFILES plus the
# release fingerprint; the value is the digest of the reviewed evidence. This file is the outside
# authority for them and so is not part of the fingerprint. Stays empty until the whole
# production pipeline has really been qualified.
REVIEWED_RELEASES = {}

# Candidates a reviewer has cleared for the local dummy QualificationSession only. Being listed
# here does not register a live profile or say an account is ready. Same seven-part key; the value
# pins the review evidence. Empty until a final candidate closure gets an independent review.
REVIEWED_QUALIFICATION_CANDIDATES = {}

_PLATFORM = 'win32'
_SDK_VERSION = '0.2.116'
_ROLE_PROFILE = 'claude-isolated-roles-v2'

# Claude CLI builds the runs below were made with: (version, binary SHA-256).
_CLI_2_1_308 = ('2.1.308', 'c9796ba22a9221586b36371b36f5b66198d66eb4badf6a4cf4a5f7b07becea53')
_CLI_2_1_309 = ('2.1.309', '5441781f2b6bbd07354b4a74560ee88c68c9bf05d6db3c7e24c452c91673dc53')
_CLI_2_1_310 = ('2.1.310', 'f9a3920634ae3b961ee92c2eb58d0051f5f8852b120983d0a4f57b6a5efeba61')


def _qualified(cli, profile_hash):
    """Registry key for a run on the usual platform, SDK and role profile."""
    version, binary_hash = cli
    return (_PLATFORM, version, binary_hash, _SDK_VERSION, _ROLE_PROFILE, profile_hash)


# Proof that sign-in was the dummy one and every native rule was enforced. It says nothing about
# a real account, real call usage, how good the output is, or whether a release may ship.
QUALIFIED_PROFILES = {
    # m2c-native-qualification: first native run: dummy sign-in and tool enforcement only.
    _qualified(
        _CLI_2_1_308, '9dcf718470e70957d07454bb8b50fbde79575a3b23d8c06e24cc9b749051116b'
    ): '98ee4e8c406091ee84db2862cbf80b11a5f15cf88f7d4d96188d5e2360822ea7',
    # m2d1-native-qualification-final: paired views, solver, typed roles and process lifetime, dummy providers.
    _qualified(
        _CLI_2_1_309, '4d346a3ae4f1afa99784fc51307258ad99a8d470ac6a0c46f1d330e6b0e656fa'
    ): '012d9e37690e8711da75a344dfee0677df8d6c690b90f689ddbb14574c82f295',
    # m2d1-native-qualification-outcome: semantic outcome footprint changed; same runtime, full suites.
    _qualified(
        _CLI_2_1_309, '958527ac69c3b5728044b22cf6d3bdebb920da7cbe46a9da261e899568ced1ef'
    ): '1f3391cf9c1bf621d3ef2de44dd181acf17dd7d922fed4a80ae66bef36c8fab4',
    # m2d1-native-qualification-format: raw artifact prompt footprint; all 20 enforcement checks.
    _qualified(
        _CLI_2_1_309, 'e7aaa5bd9902860e440349f0654f2a6ec92271770030f8bfaf6a0d584efb2a60'
    ): 'c5e0acc9150c8a4c392a4ae644761b71495dc7d70a8a6663580e0ff78e9800d0',
    # m2d1-native-qualification-observation: bounded read-only CLI observation; all 20 checks.
    _qualified(
        _CLI_2_1_309, 'be4a5866a411fdcbb68bc7728d6cec9418fac19132ca4a46dce40ac1cb45ca0b'
    ): 'fd52de7a70862b3b04d7b79c257bc11ca77262b78d85157531c3b8aabcdbc96c',
    # m2d1-native-qualification-preparation-heartbeat: heartbeat while preparing; all 20 checks.
    _qualified(
        _CLI_2_1_309, '972175a29309295afc596902ef711ea51400ba77c2f39e27aab1141f9a0f6a10'
    ): 'a84d266da09b3d4bd029eaa99a5ef3821e86e7439a7517197994cc6d89e7d109',
    # m2d1-native-qualification-skill-reads: versioned skill reads over 83 sources; all 20 local checks.
    _qualified(
        _CLI_2_1_309, '04c8c77baec04d04019752bc8abc2f9a5906e094ededfbdd56cfc3c712aef126'
    ): 'bf793edf18abf0cbeecf83983ee619ae4a4c96415b844cc488b2ed1ed9c09a4a',
    # m2-native-qualification-cli310: M2D1 merged with the M2E activation schema, first run on CLI 2.1.310.
    _qualified(
        _CLI_2_1_310, 'ee73f81305f01f7c1b43ed72744c9c2abf22ceff04b1661f60e48fd058273acd'
    ): '3bed71341ff0f181092e35617acbe73326e0dc5d4633ed7d6e33ee0b2d6881f9',
    # m3-native-qualification-cli310: store footprint at canary schema 12.
    _qualified(
        _CLI_2_1_310, '7849768b28e6793a033d7126f8780256f66bb6ce2e98b864e71eeffc9820f837'
    ): '669d299a2c1494dd466cc27c5a3f4e729207e35d4c0fa2c3037bddc8e0c763eb',
    # m4-native-qualification-cli310: store footprint at routing schema 13.
    _qualified(
        _CLI_2_1_310, '1a8a08a07394d0ab31ecab33eeed216b8b971c0d0ed0d8a5a42b131c72f3f0c1'
    ): 'a6031003c09b2f4f5cfa7db968979ebec376ea6f74a39238b231b5c0fd020bf1',
    # m5-native-qualification-cli310: store footprint at agent procedure schema 14.
    _qualified(
        _CLI_2_1_310, 'c509f9a1560d3c93631c38ad1a461d5a5430f3149cf20ab51724fab6bfd6ed19'
    ): '9ef3d110ba01f71f24378166a31cba679adcd425bdf5d680b9a3abf2cc36347d',
    # m6-native-qualification-cli310: store footprint at bundle schema 15.
    _qualified(
        _CLI_2_1_310, 'b609a52ac28ea3d8837b74b7738ee3fd5c45b9d16169bb8564ed3b7f423da403'
    ): '03337d8cfac919e427647a0e9b68f4e6641c4f2dffe31f3273261e2f1326867e',
    # m7-native-qualification-cli310: store footprint at team schema 16.
    _qualified(
        _CLI_2_1_310, '3c5543a3c14634b3736b51eb278b7c7f805554e3ab59ac8a908772230151d1f5'
    ): '6867a378c310670b094fd29d36814c41d189dac67d74de2880f6450813df250f',
    # m8-native-qualification-cli310: store footprint at library schema 17.
    _qualified(
        _CLI_2_1_310, 'fdfd0d2fca59ae27143004881945c5ba176754a333ca5882e83fe162efa69dbb'
    ): '337ad0abd2e1ff108e528a4f077e59f45d4a3584b4caf35b123c880a504c31df',
}

# Order of the pin fields after the platform in a registry key.
_PIN_FIELDS = ('cli_version', 'cli_hash', 'sdk_version', 'profile_version', 'profile_hash')
_DIGEST = re.compile(r'[0-9a-f]{64}')


def profile_qualification(pin, platform):
    """Evidence digest for this exact pin on this platform, or None when it is not qualified."""
    found = QUALIFIED_PROFILES.get((platform, *(pin[field] for field in _PIN_FIELDS)))
    if type(found) is not str or _DIGEST.fullmatch(found) is None:
        return None
    return found
