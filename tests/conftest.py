import os

# every test module builds its own API
os.environ["NINJA_SKIP_REGISTRY"] = "yes"
