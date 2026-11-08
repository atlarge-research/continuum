"""CCGRID offline catalog and paper model, sharing concrete FAST primitives."""

import importlib.util
import math
from pathlib import Path


_PATH = Path(__file__).resolve().parents[1] / "fastcontinuum-2023" / "analysis.py"
_SPEC = importlib.util.spec_from_file_location("fastcontinuum_analysis", _PATH)
_FAST = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(_FAST)


def catalog():
    """Return all seventeen source workflows, including held local/model cases."""
    return _FAST.read_json(Path(__file__).with_name("cases.json").read_bytes())


def _constraint(demand, capacity, unit):
    """Return finite fixed-model quantities, retaining signed excess as headroom."""
    headroom = capacity - demand
    if not all(math.isfinite(value) for value in (demand, capacity, headroom)):
        raise ValueError("Derived model demand, capacity and headroom must remain finite")
    return {"demand": demand, "capacity": capacity, "headroom": headroom,
            "unit": unit, "passes": demand <= capacity}


def local_constraints(processing_seconds, frequency, endpoint_cores, endpoint_quota):
    """CCGRID Eq1 breakdown; explicit normalized inputs confer no measurement proof."""
    values = [_FAST._number(value, positive=True) for value in  # pylint: disable=protected-access
              (processing_seconds, frequency, endpoint_cores, endpoint_quota)]
    processing, rate, cores, quota = values
    processing_constraint = _constraint(processing * rate, cores * quota, "normalized cores")
    return {"processing": processing_constraint, "viable": processing_constraint["passes"]}


def offload_constraints(processing_seconds, preparation_seconds, frequency, endpoints,
                        worker_cores, worker_quota, endpoint_cores, endpoint_quota,
                        demand_mbps, bandwidth_mbps):
    """CCGRID Eq2 breakdown with independently supplied decimal network demand."""
    # The explicit arguments mirror all independent variables of the paper equation.
    # pylint: disable=too-many-positional-arguments
    values = [_FAST._number(value, positive=True) for value in  # pylint: disable=protected-access
              (processing_seconds, preparation_seconds, frequency, endpoints,
               worker_cores, worker_quota, endpoint_cores, endpoint_quota,
               demand_mbps, bandwidth_mbps)]
    (processing, preparation, rate, count, cores, quota,
     sender, sender_quota, demand, bandwidth) = values
    constraints = {
        "worker_processing": _constraint(processing * rate * count, cores * quota,
                                         "normalized cores"),
        "endpoint_preparation": _constraint(preparation * rate, sender * sender_quota,
                                            "normalized cores"),
        "bandwidth": _constraint(demand, bandwidth, "decimal Mbps"),
    }
    return {**constraints, "viable": all(row["passes"] for row in constraints.values())}


def local_viable(processing_seconds, frequency, endpoint_cores, endpoint_quota):
    """CCGRID Eq1 accepts equality; derived nonfinite quantities reject."""
    return local_constraints(
        processing_seconds, frequency, endpoint_cores, endpoint_quota)["viable"]


def offload_viable(processing_seconds, preparation_seconds, frequency, endpoints,
                   worker_cores, worker_quota, endpoint_cores, endpoint_quota,
                   demand_mbps, bandwidth_mbps):
    """CCGRID Eq2: worker, sender and bandwidth constraints must all hold."""
    # pylint: disable=too-many-positional-arguments
    return offload_constraints(processing_seconds, preparation_seconds, frequency, endpoints,
                               worker_cores, worker_quota, endpoint_cores, endpoint_quota,
                               demand_mbps, bandwidth_mbps)["viable"]


def payload_mbps(mean_payload_bytes, frequency):
    """Application payload demand, including trailer; excludes transport overhead."""
    return (_FAST._number(mean_payload_bytes) * 8 *  # pylint: disable=protected-access
            _FAST._number(frequency, positive=True) / 1e6)  # pylint: disable=protected-access


def analyze(selection, root):
    """Use the same safe loader and completeness policy, with this project's cases."""
    return _FAST.analyze(selection, root, case_catalog=catalog())


if __name__ == "__main__":
    raise SystemExit(_FAST.main(case_catalog=catalog()))
