# Generating the PREP-SHOT problems

[PREP-SHOT](https://github.com/PREP-NexT/PREP-SHOT) (Pathways for Renewable Energy Planning coupling Short-term Hydropower OperaTion) is an open-source multi-zone capacity expansion model with plant-level cascading hydropower, river travel-time water balance, and multi-duration energy storage.

## Instances

This folder provides a four-step temporal-resolution ladder (`24h`, `6h`, `3h`, `1h`) of a five-zone Mainland Southeast Asia capacity expansion model spanning three milestone years (`2030`, `2040`, `2050`) solved jointly as a single perfect-foresight LP, with 95 plant-level cascading hydropower stations (57 upstream-downstream river links), variable renewables, conventional generation, multi-duration storage, inter-zonal transmission, and national CO2 emission caps.

All MPS files are exported with anonymized variable and constraint names (`c*`, `r*`), following the same convention as `benchmarks/opentepes/`. The underlying regional input dataset is not included in this repository.

## Reproducing MPS files from PREP-SHOT

Given any PREP-SHOT scenario directory containing `config.json`, `params.json`, and `input/`:

1. Install [PREP-SHOT](https://github.com/PREP-NexT/PREP-SHOT) and `highspy`:

   ```bash
   git clone https://github.com/PREP-NexT/PREP-SHOT.git
   cd PREP-SHOT
   git checkout 1b87c58dfbd22fb509db5944ccd14fd3d30416fd
   pip install -e . highspy
   ```

2. Build the linear program with fixed design water heads (`iteration_number = 1`) and export an anonymous `.mps.gz` file using the direct matrix interface (`MatrixModel.to_matrix_problem()`):

   ```python
   import json
   from pathlib import Path
   import highspy
   import numpy as np

   from prepshot._model.head_iteration import initialize_waterhead
   from prepshot.load_data import extract_config_data, process_data
   from prepshot.model import create_model

   scen_dir = Path("/path/to/scenario")
   config_data = json.loads((scen_dir / "config.json").read_text())
   req = extract_config_data(config_data)
   req["solver"] = {"solver": "highs_matrix"}
   raw_params = json.loads((scen_dir / "params.json").read_text())
   params = process_data(
       raw_params,
       str(scen_dir / config_data["general_parameters"]["input_folder"]),
       base_year=req.get("base_year"),
   )
   params.update(req)

   model = create_model(params)
   if params["isinflow"]:
       stations, years, months, hours = (
           params["station_id"],
           params["year"],
           params["month"],
           params["hour"],
       )
       old_waterhead, _ = initialize_waterhead(stations, years, months, hours, params)
       head_arr = old_waterhead.to_numpy(dtype=float, copy=False)
       row_map = {s: i for i, s in enumerate(old_waterhead.index)}
       col_map = {col: j for j, col in enumerate(old_waterhead.columns)}
       coeff_map = params["reservoir_coefficient"]
       for s in stations:
           neg_eff = -coeff_map[s] * 1e-3
           head_row = head_arr[row_map[s]]
           for y in years:
               for m in months:
                   for h in hours:
                       model.set_normalized_coefficient(
                           model.output_calc_cons[s, h, m, y],
                           model.genflow[s, h, m, y],
                           neg_eff * head_row[col_map[(y, m, h)]],
                       )

   problem = model.to_matrix_problem()
   A_csc = problem.A.tocsc()
   A_csc.sort_indices()
   A_csc.sum_duplicates()

   highs = highspy.Highs()
   lp = highspy.HighsLp()
   lp.num_col_ = A_csc.shape[1]
   lp.num_row_ = A_csc.shape[0]
   lp.col_cost_ = problem.c
   lp.col_lower_ = problem.l
   lp.col_upper_ = problem.u
   lp.row_lower_ = problem.c_l
   lp.row_upper_ = problem.c_u
   lp.offset_ = float(problem.obj_offset)
   lp.sense_ = highspy.ObjSense.kMinimize
   lp.a_matrix_.format_ = highspy.MatrixFormat.kColwise
   lp.a_matrix_.start_ = A_csc.indptr.astype(np.int32)
   lp.a_matrix_.index_ = A_csc.indices.astype(np.int32)
   lp.a_matrix_.value_ = A_csc.data
   lp.model_name_ = "prepshot-msea-5-1h"

   highs.passModel(lp)
   highs.writeModel("prepshot-msea-5-1h.mps")
   ```

3. Compress with `gzip --best prepshot-msea-5-1h.mps` (producing `prepshot-msea-5-1h.mps.gz`).

## Temporal aggregation

Coarser temporal resolutions (`dt` in `{3, 6, 24}` hours, corresponding to `2,920`, `1,460`, and `365` steps per year) are produced from the hourly inputs by:

- Averaging hourly `demand.csv` (MW), `tech_max_gen_profile.csv` (p.u.), and `reservoir_inflow.csv` (m3/s) over each contiguous `dt`-hour block (conserving annual energy and inflow volumes exactly);
- Evaluating `reservoir_storage_min.csv` and `reservoir_storage_max.csv` at the end of each `dt`-hour block (`h = k * dt`);
- Setting `general_parameters.dt = dt` and `general_parameters.hour = 8760 // dt` in `config.json` (PREP-SHOT scales river travel delays by `int(delay / dt)` internally).
