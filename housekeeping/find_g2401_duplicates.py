
from pathlib import Path
import polars as pl

root = Path(
    "/product_data/data/pay/Kenya/git/"
    "gawkenyadata/level1/mkn"
)

for year, month in [(2024, 2), (2024, 3), (2025, 10)]:
    path = root / str(year) / f"{month:02d}" / "g2401.parquet"
    df = pl.read_parquet(path)

    duplicates = (
        df.group_by("dtm")
        .len()
        .filter(pl.col("len") > 1)
    )

    repeated = int(duplicates["len"].sum() or 0)

    print(f"\n{year}-{month:02d}")
    print(f"Total rows:                 {df.height:,}")
    print(f"Duplicated timestamps:      {duplicates.height:,}")
    print(f"Rows sharing timestamps:    {repeated:,}")
    print(f"Excess timestamp rows:      {repeated - duplicates.height:,}")
    print(f"Exact duplicate rows:       {int(df.is_duplicated().sum()):,}")

    if not duplicates.is_empty():
        print("\nExamples:")
        print(
            df.join(
                duplicates.select("dtm"), on="dtm"
            )
            .select([
                c for c in [
                    "dtm",
                    "solenoid_valves",
                    "CO2_dry_sync",
                    "f_CO2_dry_sync",
                ]
                if c in df.columns
            ])
            .sort("dtm")
            .head(12)
        )
