# keeps makemkv registered, using the free beta key posted on the makemkv forum
import html
import logging
import re
import urllib.request

import platform_support

logger = logging.getLogger(__name__)


# raised when makemkv can't be activated
class ActivationError(Exception):
    pass


class MakeMKVActivation:
    # forum post with the current beta key
    BETA_KEY_URL = 'https://forum.makemkv.com/forum/viewtopic.php?t=1053'
    # beta keys start with this, purchased keys don't and never expire
    BETA_KEY_PREFIX = 'T-'
    # seconds to wait for the forum
    FETCH_TIMEOUT = 15.0

    # the key is posted in a code block: <code>T-...</code>
    _beta_key_exp = re.compile(r'<code>\s*(T-[A-Za-z0-9_@]+)\s*</code>')

    def current_key(self) -> str | None:
        # registration key makemkv is using, None if none is stored
        return platform_support.read_makemkv_key()

    def is_beta_key(self, key: str) -> bool:
        return key.startswith(self.BETA_KEY_PREFIX)

    def fetch_beta_key(self) -> str:
        # download the forum post and pull the current beta key out of it
        request = urllib.request.Request(self.BETA_KEY_URL, headers={'User-Agent': 'Mozilla/5.0 (compatible; discman)'})
        try:
            with urllib.request.urlopen(request, timeout=self.FETCH_TIMEOUT) as response:
                page = response.read().decode('utf-8', errors='replace')
        except OSError as e:
            raise ActivationError(f'could not download the beta key page: {e}') from e
        match = self._beta_key_exp.search(html.unescape(page))
        if match is None: raise ActivationError(f'no beta key found at {self.BETA_KEY_URL}')
        return match.group(1)

    def is_activated(self) -> bool:
        # purchased keys never expire, a beta key is only valid while it's the one currently posted
        key = self.current_key()
        if key is None: return False
        if not self.is_beta_key(key): return True
        return key == self.fetch_beta_key()

    def activate(self, key: str):
        # store the key where makemkv reads it, then check it took
        try:
            platform_support.write_makemkv_key(key)
        except OSError as e:
            raise ActivationError(f'could not save the makemkv key: {e}') from e
        if self.current_key() != key: raise ActivationError('makemkv key did not save')

    def key_to_install(self) -> str | None:
        # beta key makemkv needs installed, None if it already has a valid key
        key = self.current_key()
        if key is not None and not self.is_beta_key(key): return None

        try:
            beta_key = self.fetch_beta_key()
        except ActivationError as e:
            # offline: keep any beta key already stored, it may still be valid
            if key is None: raise
            logger.warning('could not check for a newer makemkv beta key, keeping the current one: %s', e)
            return None

        return None if key == beta_key else beta_key

    def ensure_activated(self) -> bool:
        # install the current beta key unless makemkv already has a valid key, returns True if a key was installed
        key = self.key_to_install()
        if key is None: return False
        self.activate(key)
        logger.info('installed the current makemkv beta key')
        return True
