"""Run the delivery canary: python scripts/canary.py --project C:/caventra --tasks 270,271,272 --min-delivery 0.6"""

from stagemesh.canary import main

if __name__ == "__main__":
    raise SystemExit(main())
