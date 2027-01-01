# SPDX-License-Identifier: MIT
# Copyright (c) 2026 OpenNAOE contributors
"""Holtrop and Mennen (1982) with the revisions of Holtrop (1984): the resistance terms.

Taken unchanged from the Python reference implementation of the OpenNAOE Resistance and
Propulsion tool (holtrop.py, version 1.0.1), from its beginning to ``resistance``; the
Quick estimate uses its wave, bulb and transom terms. Only the import of the ITTC 1957 line,
which that tool keeps in another module, is replaced by the function below. The coded
constants are cited equations of the method. SI throughout; entrance angle in degrees.
"""
from __future__ import annotations

from dataclasses import dataclass
from math import cos, exp, isfinite, log10, sqrt


def cf_ittc57(reynolds):
    """The ITTC 1957 model-ship correlation line; Re below 500 000 is refused."""
    number("Re", reynolds, minimum=0, strict=True)
    if reynolds < 500_000:
        raise ValueError("Reynolds number is below 500,000, the lowest value for which the "
                         "ITTC 1957 friction line is applied")
    return 0.075 / (log10(reynolds) - 2) ** 2


VERSION = "1.0.1"
EDITIONS = ("HM1982", "H1984")


def number(name, x, *, minimum=None, strict=False):
    if isinstance(x, bool) or not isinstance(x, (int, float)) or not isfinite(x):
        raise ValueError(f"{name} must be a finite number")
    if minimum is not None and (x <= minimum if strict else x < minimum):
        raise ValueError(f"{name} must be {'>' if strict else '>='} {minimum}")
    return x


@dataclass(frozen=True)
class Appendage:
    area_m2: float
    one_plus_k2: float

    def __post_init__(self):
        number("appendage area", self.area_m2, minimum=0, strict=True)
        number("appendage 1+k2", self.one_plus_k2, minimum=1)


@dataclass(frozen=True)
class Hull:
    length_waterline_m: float
    breadth_m: float
    draught_forward_m: float
    draught_aft_m: float
    displacement_m3: float
    midship_coefficient: float
    waterplane_coefficient: float
    lcb_percent_forward_mid_lwl: float
    bulb_area_m2: float
    bulb_height_m: float
    transom_area_m2: float
    stern_coefficient: float
    wetted_area_m2: float | str  # positive value or explicit "estimate"
    entrance_angle_deg: float | str  # (0,90) or explicit "estimate"
    appendages: tuple[Appendage, ...]

    def __post_init__(self):
        for key in ("length_waterline_m", "breadth_m", "draught_forward_m",
                    "draught_aft_m", "displacement_m3"):
            number(key, getattr(self, key), minimum=0, strict=True)
        for key in ("midship_coefficient", "waterplane_coefficient"):
            x = number(key, getattr(self, key), minimum=0, strict=True)
            if x > 1:
                raise ValueError(f"{key} must be <= 1")
        number("LCB", self.lcb_percent_forward_mid_lwl)
        if not -50 < self.lcb_percent_forward_mid_lwl < 50:
            raise ValueError("LCB must lie between the waterline endpoints")
        for key in ("bulb_area_m2", "bulb_height_m", "transom_area_m2"):
            number(key, getattr(self, key), minimum=0)
        if self.bulb_area_m2 == 0 and self.bulb_height_m != 0:
            raise ValueError("no-bulb branch requires area=height=0 explicitly")
        number("stern coefficient", self.stern_coefficient)
        if not -25 <= self.stern_coefficient <= 10:
            raise ValueError("the stern shape coefficient must lie between -25 and 10")
        if self.wetted_area_m2 != "estimate":
            number("wetted area", self.wetted_area_m2, minimum=0, strict=True)
        if self.entrance_angle_deg != "estimate":
            x = number("entrance angle", self.entrance_angle_deg, minimum=0, strict=True)
            if x >= 90:
                raise ValueError("entrance half-angle must be < 90 degrees")
        object.__setattr__(self, "appendages", tuple(self.appendages))
        if any(not isinstance(a, Appendage) for a in self.appendages):
            raise ValueError("appendages must contain Appendage objects")


def lcb_from_ap(*, x_cb_m, x_aft_waterline_m, length_waterline_m):
    """AP-frame x forward; aft WL coordinate must be explicitly supplied."""
    number("x_CB", x_cb_m)
    number("x_aft_waterline", x_aft_waterline_m)
    number("Lwl", length_waterline_m, minimum=0, strict=True)
    return 100 * ((x_cb_m-x_aft_waterline_m)/length_waterline_m - 0.5)


def coefficients(h: Hull, edition: str):
    """Geometry-only coefficients, with no automatic missing-geometry fill."""
    if edition not in EDITIONS:
        raise ValueError(f"edition must be one of {EDITIONS}")
    if edition == "HM1982" and h.stern_coefficient < -10:
        raise ValueError("1982 stern guard excludes the 1984 gondola extension")
    L, B = h.length_waterline_m, h.breadth_m
    TF, TA = h.draught_forward_m, h.draught_aft_m
    T, vol = (TF+TA)/2, h.displacement_m3
    cm, cwp, lcb = h.midship_coefficient, h.waterplane_coefficient, h.lcb_percent_forward_mid_lwl
    cb = vol/(L*B*T)
    cp = cb/cm
    if not 0 < cb <= 1 or not 0 < cp < 1 or abs(4*cp-1) < 1e-12:
        raise ValueError("invalid CB/CP or singular CP=0.25")
    lr = L*(1-cp + 0.06*cp*lcb/(4*cp-1))
    number("length of run", lr, minimum=0, strict=True)
    if L/B <= 2:
        raise ValueError("L/B must exceed 2; the method is not applied to shorter, beamier hulls")
    if h.bulb_area_m2:
        if h.bulb_height_m > 0.6*TF:
            raise ValueError("the bulb centroid height hB exceeds 0.6 TF, the upper limit Holtrop (1984) gives for the bulb term; it is not reduced to that limit")
        if TF-h.bulb_height_m-0.25*sqrt(h.bulb_area_m2) <= 0:
            raise ValueError("bulb immersion term must be positive")
        c3 = 0.56*h.bulb_area_m2**1.5 / (B*T*(0.31*sqrt(h.bulb_area_m2)+TF-h.bulb_height_m))
    else:
        c3 = 0.0
    c2 = exp(-1.89*sqrt(c3))
    c5 = 1-0.8*h.transom_area_m2/(B*T*cm)
    number("wave transom coefficient c5", c5, minimum=0)
    if h.wetted_area_m2 == "estimate":
        S = L*(2*T+B)*sqrt(cm)*(0.453+0.4425*cb-0.2862*cm-0.003467*B/T+0.3696*cwp)+2.38*h.bulb_area_m2/cb
        number("estimated wetted area", S, minimum=0, strict=True)
    else:
        S = h.wetted_area_m2
    if h.entrance_angle_deg == "estimate":
        base = 1-cp-0.0225*lcb
        if base <= 0 or cwp >= 1:
            raise ValueError("entrance estimate requires 1-CP-0.0225LCB>0 and CWP<1")
        ie = 1+89*exp(-(L/B)**0.80856*(1-cwp)**0.30484*base**0.6367*(lr/B)**0.34574*(100*vol/L**3)**0.16302)
    else:
        ie = h.entrance_angle_deg
    if not 0 < ie < 90:
        raise ValueError("entrance angle reached a singular endpoint")
    c12 = ((T/L)**0.2228446 if T/L >= 0.05 else
           48.20*(T/L-0.02)**2.078+0.479948 if T/L > 0.02 else 0.479948)
    c13, c14 = 1+0.003*h.stern_coefficient, 1+0.011*h.stern_coefficient
    if edition == "HM1982":
        if cp >= 0.95 or 1-cp+0.0225*lcb <= 0:
            raise ValueError("1982 form-factor bases must be positive")
        ff = c13*(0.93+c12*(B/lr)**0.92497*(0.95-cp)**(-0.521448)*(1-cp+0.0225*lcb)**0.6906)
    else:
        ff = 0.93+0.487118*c14*(B/L)**1.06806*(T/L)**0.46106*(L/lr)**0.121563*(L**3/vol)**0.36486*(1-cp)**(-0.604247)
    # Total form factor of hull and appendages, 1+k = 1+k1+[(1+k2)eq-(1+k1)]S_APP/S_tot with S_tot = S+S_APP
    # (Holtrop and Mennen, 1978, p.253). It enters CV=(1+k)CF+CA (H82 p.168, H84 p.274); RV and RAPP keep 1+k1 and 1+k2.
    sapp = sum(a.area_m2 for a in h.appendages)
    k2_eq = sum(a.area_m2*a.one_plus_k2 for a in h.appendages)/sapp if sapp else ff
    one_plus_k = ff+(k2_eq-ff)*sapp/(S+sapp)
    ratio = B/L
    c7 = (0.229577*ratio**0.33333 if ratio < 0.11 else
          ratio if ratio <= 0.25 else 0.5-0.0625/ratio)
    c1 = 2223105*c7**3.78613*(T/B)**1.07961*(90-ie)**(-1.37565)
    c16 = 8.07981*cp-13.8673*cp**2+6.984388*cp**3 if cp < 0.8 else 1.73014-0.7067*cp
    m1 = 0.0140407*L/T-1.75254*vol**(1/3)/L-4.79323*B/L-c16
    slender = L**3/vol
    cutoff = 1727 if edition == "HM1982" else 1726.91
    c15 = (-1.69385 if slender < 512 else
           0.0 if slender >= cutoff else -1.69385+(L/vol**(1/3)-8)/2.36)
    lam = 1.446*cp-0.03*L/B if L/B < 12 else 1.446*cp-0.36
    c17 = 6919.3*cm**(-1.3346)*(vol/L**3)**2.00977*(L/B-2)**1.40692
    m3 = -7.2035*(B/L)**0.326869*(T/B)**0.605375
    c4 = min(TF/L, 0.04)
    ca = 0.006*(L+100)**(-0.16)-0.00205+0.003*sqrt(L/7.5)*cb**4*c2*(0.04-c4)
    return dict(L=L, B=B, T=T, TF=TF, TA=TA, volume=vol, CB=cb, CP=cp, CM=cm,
                CWP=cwp, lcb=lcb, LR=lr, S=S, iE=ie, one_plus_k1=ff, one_plus_k=one_plus_k,
                c1=c1, c2=c2, c3=c3, c4=c4, c5=c5, c7=c7, c12=c12,
                c13=c13, c14=c14, c15=c15, c16=c16, c17=c17,
                m1=m1, m3=m3, wavelength_lambda=lam, CA=ca)


def wave_resistance(c, fn, rho, g, edition):
    number("Fn", fn, minimum=0, strict=True)
    def low(f):
        oscillation = (c["c15"]*c["CP"]**2*exp(-0.1*f**(-2)) if edition == "HM1982"
                       else c["c15"]*0.4*exp(-0.034*f**(-3.29)))
        return c["c1"]*c["c2"]*c["c5"]*c["volume"]*rho*g*exp(c["m1"]*f**(-0.9)+oscillation*cos(c["wavelength_lambda"]*f**(-2)))
    def high(f):
        m4 = c["c15"]*0.4*exp(-0.034*f**(-3.29))
        return c["c17"]*c["c2"]*c["c5"]*c["volume"]*rho*g*exp(c["m3"]*f**(-0.9)+m4*cos(c["wavelength_lambda"]*f**(-2)))
    if edition == "HM1982":
        return low(fn), "1982"
    if edition != "H1984":
        raise ValueError("unknown edition")
    if fn <= 0.4:
        return low(fn), "1984-low"
    if fn >= 0.55:
        return high(fn), "1984-high"
    a, b = low(0.4), high(0.55)
    return a+(fn-0.4)*(b-a)/0.15, "1984-interpolated"


def area_for(h, c, basis):
    if basis not in ("hull", "hull_plus_appendages"):
        raise ValueError("area basis must be hull or hull_plus_appendages")
    return c["S"]+(sum(a.area_m2 for a in h.appendages) if basis == "hull_plus_appendages" else 0)


def resistance(h: Hull, *, speed_mps, rho, nu, g, edition, correlation_area_basis,
               calculation_mode="full_scale"):
    """Full-scale estimate or explicit smooth-model diagnostic; no extrapolation."""
    if calculation_mode not in ("full_scale", "model_scale"):
        raise ValueError("calculation_mode must be full_scale or model_scale")
    for key, x in (("speed", speed_mps), ("rho", rho), ("nu", nu), ("g", g)):
        number(key, x, minimum=0, strict=True)
    c = coefficients(h, edition)
    V = speed_mps
    re, fn = V*c["L"]/nu, V/sqrt(g*c["L"])
    cf = cf_ittc57(re)
    q = 0.5*rho*V**2
    rf = q*c["S"]*cf
    rv = rf*c["one_plus_k1"]
    rapp = q*cf*sum(a.area_m2*a.one_plus_k2 for a in h.appendages)
    rw, branch = wave_resistance(c, fn, rho, g, edition)
    if h.bulb_area_m2:
        pb = 0.56*sqrt(h.bulb_area_m2)/(c["TF"]-1.5*h.bulb_height_m)
        fni = V/sqrt(g*(c["TF"]-h.bulb_height_m-0.25*sqrt(h.bulb_area_m2))+0.15*V**2)
        rb = 0.11*exp(-3/pb**2)*fni**3*h.bulb_area_m2**1.5*rho*g/(1+fni**2)
    else:
        pb, fni, rb = None, None, 0.0
    if h.transom_area_m2:
        fnt = V/sqrt(2*g*h.transom_area_m2/(c["B"]*(1+c["CWP"])))
        c6 = 0.2*(1-0.2*fnt) if fnt < 5 else 0.0
        rtr = q*h.transom_area_m2*c6
    else:
        fnt, c6, rtr = None, 0.0, 0.0
    sa = area_for(h, c, correlation_area_basis)
    ca_applied = c["CA"] if calculation_mode == "full_scale" else 0.0
    ra = q*sa*ca_applied
    rt = rv+rapp+rw+rb+rtr+ra
    if not isfinite(rt) or rt <= 0:
        raise ValueError("nonpositive or nonfinite total resistance")
    c.update(calculation_mode=calculation_mode, Re=re, Fn=fn, CF=cf, CA_applied=ca_applied, CV=c["one_plus_k"]*cf+ca_applied,
             PB=pb, Fni=fni, FnT=fnt, c6=c6, S_correlation=sa)
    return {"version": VERSION, "edition": edition, "wave_branch": branch,
            "speed_mps": V, "calculation_mode": calculation_mode, "correlation_area_basis": correlation_area_basis,
            "RF_N": rf, "RV_N": rv, "RAPP_N": rapp,
            "RW_N": rw, "RB_N": rb, "RTR_N": rtr, "RA_N": ra,
            "RT_N": rt, "PE_W": rt*V, "coefficients": c,
            "assumptions": ["calm deep water; conventional displacement hull",
                            ("full-scale empirical estimate; no model-to-ship extrapolation" if calculation_mode == "full_scale" else "smooth-model diagnostic adaptation; no full-scale extrapolation"),
                            ("CA includes standard roughness and still-air allowance" if calculation_mode == "full_scale" else "CA=0 in resistance and viscous wake input; empirical model-scale applicability not established"),
                            "no extra roughness, tunnels, wind, waves or sea margin"],
            "status": "empirical estimate by the cited method; no matched experimental validation of this result",
            "applicability": "not_assessed_numeric_range_fn_above_0.5" if fn > 0.5 else "not_assessed_numeric_range"}
