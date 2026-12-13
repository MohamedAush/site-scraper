"""Loads config.yaml and answers questions about hosts and URLs."""
from __future__ import annotations

import fnmatch
import ipaddress
import re
from pathlib import Path
from urllib.parse import urlsplit

import yaml

SEVERITIES = ["High", "Medium", "Low"]
DEFAULT_PATH = Path(__file__).resolve().parent.parent / "config.yaml"


class ConfigError(Exception):
    pass


def in_domains(host, domains):
    return any(host == d or host.endswith("." + d) for d in domains)


class Config:
    def __init__(self, data, folder):
        self.data = data
        self.folder = Path(folder)
        self.site = data["site"]
        self.http = data["http"]
        self.host = self.site["host"]
        self.site_hosts = {self.host, *self.site.get("aliases", [])}
        self.languages = self.site["languages"]
        self.origin = f"https://{self.host}"

        self.severity = {}
        for rule, value in data["rules"].items():
            # YAML reads a bare `off` as False
            if value is False or str(value).lower() == "off":
                continue
            value = str(value).capitalize()
            if value not in SEVERITIES:
                raise ConfigError(f"rules.{rule}: severity must be High, Medium, Low or off")
            self.severity[rule] = value

        self._never = [re.compile(p, re.I) for p in self.site["never_request"]]
        self.soft_404 = [re.compile(p, re.I) for p in data["soft_404_patterns"]]
        self.org_patterns = [re.compile(p, re.I) for p in data["orgs"]["patterns"]]
        ignore = data.get("ignore") or {}
        self._ignore_domains = [d.lower() for d in ignore.get("domains") or []]
        self._ignore_urls = ignore.get("urls") or []
        self.database = self.folder / data["storage"]["database"]
        self.reports = self.folder / data["storage"]["reports"]

    @classmethod
    def load(cls, path=None):
        if path is None:
            local = Path.cwd() / "config.yaml"
            path = local if local.exists() else DEFAULT_PATH
        path = Path(path)
        try:
            data = yaml.safe_load(path.read_text(encoding="utf-8"))
            return cls(data, path.resolve().parent)
        except OSError as e:
            raise ConfigError(f"Cannot read {path}: {e}")
        except yaml.YAMLError as e:
            raise ConfigError(f"{path} is not valid YAML: {e}")
        except re.error as e:
            raise ConfigError(f"{path} has an invalid pattern: {e}")
        except (KeyError, TypeError) as e:
            raise ConfigError(f"{path} has a missing or wrong setting: {e}")

    @property
    def user_agent(self):
        contact = self.http.get("contact")
        return "govmv-linkcheck/1.0" + (f" (+{contact})" if contact else "")

    def is_site(self, url):
        return (urlsplit(url).hostname or "") in self.site_hosts

    def split_language(self, path):
        """'/en/about' -> ('en', '/about'); '/services' -> (None, '/services')"""
        first, _, rest = path.lstrip("/").partition("/")
        if first in self.languages:
            return first, "/" + rest
        return None, path

    @property
    def ministries(self):
        return self.data["orgs"].get("names") or {}

    def ministry_codes(self, values):
        """Checks --site values. Returns sorted codes; raises ConfigError for an unknown one."""
        known = {code.lower(): code for code in self.ministries}
        for value in values:
            if value.lower() not in known:
                raise ConfigError(f"Unknown site “{value}”. See the list with: linkcheck sites\n"
                                  "To add a site, put its code and name under orgs.names in config.yaml.")
        return sorted({known[v.lower()] for v in values})

    def ministry_seeds(self, codes):
        return [f"{self.origin}/{language}{self.site['ministry_path'].format(code=code)}"
                for code in codes for language in self.languages]

    def in_scope(self, url, codes):
        """True when the page belongs to one of the ministries, or when there is no restriction."""
        if not codes:
            return True
        _, path = self.split_language(urlsplit(url).path)
        prefixes = [self.site["ministry_path"].format(code=code) for code in codes]
        return self.is_site(url) and any(path == p or path.startswith(p + "/") for p in prefixes)

    def is_staging(self, url):
        host = urlsplit(url).hostname or ""
        if host in self.site_hosts:
            return False
        if in_domains(host, self.data["staging_hosts"]):
            return True
        try:
            ip = ipaddress.ip_address(host)
        except ValueError:
            return False
        return ip.is_private or ip.is_loopback or ip.is_link_local

    def is_ignored(self, url):
        host = urlsplit(url).hostname or ""
        return in_domains(host, self._ignore_domains) or any(
            fnmatch.fnmatchcase(url, pattern) for pattern in self._ignore_urls)

    def may_request(self, url):
        """False for links that are judged without opening them, or that must never be opened."""
        if urlsplit(url).scheme not in ("http", "https"):
            return False
        if self.is_staging(url) or self.is_ignored(url):
            return False
        if self.is_site(url):
            path = urlsplit(url).path
            return not any(p.search(path) for p in self._never)
        return True
