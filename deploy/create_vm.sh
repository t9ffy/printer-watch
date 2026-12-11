#!/usr/bin/env bash
# Создание VM под printerwatch (с запасом под будущий Zabbix) на Proxmox.
# Запускать на хосте Proxmox от root.
#
# Использование:
#   ./create_vm.sh <VMID> <ИМЯ> <IP> [ХРАНИЛИЩЕ] [БРИДЖ] [VLAN] [КЛЮЧ.pub]
#   ./create_vm.sh 235 printerwatch 10.1.1.235 local-lvm vmbr0 "" /root/deploy.pub
#
# Сначала проверьте окружение на хосте:
#   pvesh get /cluster/resources --type storage   # имя хранилища
#   ip -br link                                   # имя бриджа (vmbr0/br0)
#   free -h && df -h                             # ресурсы
set -euo pipefail

VMID="${1:?укажите VMID, например 240}"
NAME="${2:?укажите имя VM}"
IP="${3:?укажите IP, например 10.1.1.240}"
STORAGE="${4:-local-lvm}"
BRIDGE="${5:-vmbr0}"
VLAN="${6:-}"
PUBKEY="${7:-/root/.ssh/authorized_keys}"

GATEWAY=10.1.1.1
DNS=10.1.1.5
IMG=ubuntu-24.04-server-cloudimg-amd64.img
IMG_URL=https://cloud-images.ubuntu.com/noble/current/noble-server-cloudimg-amd64.img

# 1. Cloud image (один раз)
if [[ ! -f "$IMG" ]]; then
  echo "Скачиваю $IMG_URL ..."
  curl -fLo "$IMG" "$IMG_URL"
fi

# 2. VM: 4 vCPU / 6 ГБ RAM — хватает printerwatch + Zabbix + мост.
qm create "$VMID" \
  --name "$NAME" \
  --ostype l26 \
  --cores 4 --memory 6144 --balloon 0 \
  --net0 "virtio,bridge=${BRIDGE}${VLAN:+,tag=$VLAN}" \
  --scsihw virtio-scsi-pci \
  --serial0 socket --vga serial0 \
  --agent enabled=1

# 3. Диск из cloud image + расширение до 60 ГБ (thin)
qm importdisk "$VMID" "$IMG" "$STORAGE"
qm set "$VMID" --scsi0 "${STORAGE}:vm-${VMID}-disk-0"
# Для zfspool PVE не создаёт cloudinit-диск автоматически — делаем явно,
# иначе VM поднимется без ключей и статики (по DHCP).
qm set "$VMID" --ide2 "${STORAGE}:cloudinit"
qm set "$VMID" --boot order=scsi0
qm resize "$VMID" scsi0 60G

# 4. Cloud-init: пользователь, ключ, статический IP в сети принтеров
qm set "$VMID" --ciuser ubuntu
if [[ -f "$PUBKEY" ]]; then
  qm set "$VMID" --sshkeys "$PUBKEY"
fi
qm set "$VMID" \
  --nameserver "$DNS" --searchdomain local \
  --ipconfig0 "ip=${IP}/24,gw=${GATEWAY}"

# 5. Поехали
qm start "$VMID"
cat <<EOF

VM $NAME ($VMID) создана и запущена, IP $IP.
Подождите ~30 сек (cloud-init), затем:
  ssh ubuntu@$IP

После входа на VM — развертывание printerwatch:
  sudo bash deploy/install.sh
  sudo nano /etc/printerwatch/printerwatch.env   # токен + chat_id
  sudo systemctl restart printerwatch
EOF
