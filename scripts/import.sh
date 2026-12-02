#!/bin/bash
#SBATCH --job-name=import
#SBATCH --output=logs/%x_%j.out
#SBATCH --qos=nf
#SBATCH --ntasks=1
#SBATCH --cpus-per-task=8
#SBATCH --mem-per-cpu=2G
#SBATCH --time=1-00:00:00

set -e

module purge
module load python3/3.12.11
module load uv/0.13.4
module load rclone

cd packages/caerra-grib
uv run --frozen caerra-import "$@"
