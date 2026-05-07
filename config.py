# config.py — Food Pantry Access Analyzer
# NYC Tri-State Area: 5 Boroughs + NJ + CT Fairfield

# ------------------------------------------------------------------
# Census API key (optional — free at api.census.gov/data/key_signup.html)
# Without it the API still works, just rate-limited.
# ------------------------------------------------------------------
CENSUS_API_KEY = ""

# ------------------------------------------------------------------
# Geographic scope
# ------------------------------------------------------------------
COUNTIES = {
    "36": ["005", "047", "061", "081", "085"],  # NY: Bronx, Brooklyn, Manhattan, Queens, Staten Island
    "34": ["003", "017", "013", "039", "031"],  # NJ: Bergen, Hudson, Essex, Union, Passaic
    "09": ["001"],                               # CT: Fairfield
}

COUNTY_NAMES = {
    "36005": "Bronx",
    "36047": "Brooklyn",
    "36061": "Manhattan",
    "36081": "Queens",
    "36085": "Staten Island",
    "34003": "Bergen, NJ",
    "34017": "Hudson, NJ",
    "34013": "Essex, NJ",
    "34039": "Union, NJ",
    "34031": "Passaic, NJ",
    "09001": "Fairfield, CT",
}

# Bounding box for Overpass API query [south, west, north, east]
BOUNDING_BOX = "40.35,-74.60,41.40,-73.40"

# ------------------------------------------------------------------
# Scoring thresholds
# ------------------------------------------------------------------
# "Low income" = poverty rate >= 20% OR median income <= 80% of area median
LOW_INCOME_POVERTY_THRESHOLD = 0.20
LOW_INCOME_INCOME_FRACTION   = 0.80

# "Adequate density" = >= 1 pantry per 10,000 residents
# (National avg is ~0.484/10k; NYC is denser so we use a higher bar)
ADEQUATE_DENSITY_THRESHOLD = 1.0

# National benchmark (for display only)
NATIONAL_PANTRIES_PER_100K = 4.84

# ------------------------------------------------------------------
# ACS data settings
# ------------------------------------------------------------------
ACS_YEAR = "2022"
ACS_VARIABLES = [
    "NAME",
    "B01003_001E",  # Total population
    "B17001_001E",  # Population for poverty determination
    "B17001_002E",  # Below poverty level
    "B19013_001E",  # Median household income
]

# ------------------------------------------------------------------
# Paths
# ------------------------------------------------------------------
DATA_DIR = "data"
