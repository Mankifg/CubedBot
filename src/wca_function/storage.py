import requests
from bs4 import BeautifulSoup

import json
from src.wca_countries import COUNTRIES_DICT, c_data, load_countries



WCA_BASE = "https://www.worldcubeassociation.org"
COUNTRIES_API = WCA_BASE + "/api/v0/countries"
USER_ENDPOINT = WCA_BASE + "/api/v0/persons/{}"
SINGLE_COMP_BY_ID = WCA_BASE + "/api/v0/competitions/{}"
COMPETITION_INDEX_API = WCA_BASE + "/api/v0/competition_index"

WCA_USER_URL = "https://www.worldcubeassociation.org/persons/{}"

LAT_RANGE = [43.8,50.2]
LON_RANGE = [8.8,20.7]
