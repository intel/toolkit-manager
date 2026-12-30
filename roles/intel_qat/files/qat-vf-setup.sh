#!/bin/sh
# Prepares the QAT crypto devices of this node for pods, and leaves every other QAT device alone:
# a QAT device in compression mode (dc) keeps no VFs, so the kernel and other users keep it.
#   setup    : for each QAT device in a crypto mode (asym or sym in cfg_services), optionally set
#              QAT_SERVICES (only while it has no VFs), enable its VFs, bind them to vfio-pci and
#              give their device files the group QAT_GID.
#   teardown : turn the VFs of those crypto devices off again.
set -eu
MODE="${1:-setup}"; PFS="4940 4942 4944 4946 4948 37c8"; n_pf=0; n_vf=0
for dev in /sys/bus/pci/devices/*; do
  [ "$(cat "$dev/vendor")" = "0x8086" ] || continue
  id=$(sed 's/^0x//' "$dev/device"); case " $PFS " in *" $id "*) ;; *) continue ;; esac
  [ -r "$dev/qat/cfg_services" ] || continue
  svc=$(cat "$dev/qat/cfg_services")
  case "$svc" in *asym*|*sym*) ;; *) echo "skip $(basename "$dev"): services '$svc' (not crypto)"; continue ;; esac
  if [ "$MODE" = teardown ]; then
    # The QAT PF driver only removes VFs while the device is down (writing 0 while it runs fails).
    if [ "$(cat "$dev/sriov_numvfs")" != 0 ]; then
      echo down > "$dev/qat/state"; echo 0 > "$dev/sriov_numvfs"; echo up > "$dev/qat/state"
    fi
    echo "VFs off: $(basename "$dev")"; n_pf=$((n_pf+1)); continue
  fi
  if [ -n "${QAT_SERVICES:-}" ] && [ "$svc" != "$QAT_SERVICES" ] && [ "$(cat "$dev/sriov_numvfs")" = 0 ]; then
    echo down > "$dev/qat/state"; echo "$QAT_SERVICES" > "$dev/qat/cfg_services"; echo up > "$dev/qat/state"
    echo "$(basename "$dev"): services $svc -> $QAT_SERVICES"
  fi
  if [ "$(cat "$dev/sriov_numvfs")" = 0 ]; then cat "$dev/sriov_totalvfs" > "$dev/sriov_numvfs"; fi
  n_pf=$((n_pf+1))
  for vfl in "$dev"/virtfn*; do
    vf=$(basename "$(readlink "$vfl")"); vdev="/sys/bus/pci/devices/$vf"
    if [ -e "$vdev/driver" ]; then drv=$(basename "$(readlink "$vdev/driver")"); else drv=""; fi
    if [ "$drv" != vfio-pci ]; then
      [ -n "$drv" ] && echo "$vf" > "$vdev/driver/unbind"
      echo vfio-pci > "$vdev/driver_override"; echo "$vf" > /sys/bus/pci/drivers_probe
    fi
    g=$(basename "$(readlink "$vdev/iommu_group")")
    i=0; while [ ! -e "/dev/vfio/$g" ] && [ $i -lt 50 ]; do sleep 0.1; i=$((i+1)); done
    chgrp "$QAT_GID" "/dev/vfio/$g"; chmod 0660 "/dev/vfio/$g"; n_vf=$((n_vf+1))
  done
done
if [ "$MODE" = teardown ]; then echo "qat-vf-setup: VFs turned off on $n_pf crypto device(s)"; else
  echo "qat-vf-setup: $n_pf crypto device(s), $n_vf VF(s) on vfio-pci with group $QAT_GID"; fi
