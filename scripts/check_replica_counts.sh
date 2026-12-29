
set -Eeuo pipefail

# ==========================================
# ПРОВЕРКА СОГЛАСОВАННОСТИ РЕПЛИК CLICKHOUSE
# ==========================================

BASTION="${G2_BASTION:-178.237.199.16}"
KEY="${G2_SSH_KEY:-$HOME/.ssh/g2_team}"

REPORT_DIR="reports/chaos"
mkdir -p "$REPORT_DIR"

TIMESTAMP="$(date -u +%Y%m%dT%H%M%SZ)"
REPORT="$REPORT_DIR/replica-counts-$TIMESTAMP.tsv"

TARGETS=(
    "1 ch1r1 1 9000"
    "1 ch1r2 2 9000"
    "2 ch2r1 2 9001"
    "2 ch2r2 3 9000"
    "3 ch3r1 3 9001"
    "3 ch3r2 1 9001"
)

declare -A SHARD_COUNTS
STATUS=0

printf 'shard\tinstance\tdc\trows\n' > "$REPORT"

echo "=== Проверка репликации ClickHouse ==="

for target in "${TARGETS[@]}"; do

    read -r shard instance dc port <<< "$target"

    echo "Проверяем $instance (DC$dc)..."

    if ! rows=$(ssh \
        -i "$KEY" \
        -o IdentitiesOnly=yes \
        -o ConnectTimeout=10 \
        -o "ProxyCommand=ssh -i $KEY -o IdentitiesOnly=yes -W %h:%p root@$BASTION" \
        "ansible@10.22.$dc.10" \
        "clickhouse-client --port $port --query 'SELECT count() FROM analytics.events SETTINGS max_execution_time=15'"); then

        echo "[ERROR] Запрос к $instance не выполнен"
        STATUS=1
        continue
    fi

    if [[ ! "$rows" =~ ^[0-9]+$ ]]; then
        echo "[ERROR] Некорректный результат: $rows"
        STATUS=1
        continue
    fi

    printf '%s\t%s\t%s\t%s\n' \
        "$shard" "$instance" "$dc" "$rows" >> "$REPORT"

    echo "  Строк: $rows"

    if [[ -z "${SHARD_COUNTS[$shard]+set}" ]]; then
        SHARD_COUNTS[$shard]="$rows"
    else
        if [[ "${SHARD_COUNTS[$shard]}" == "$rows" ]]; then
            echo "  [OK] Число строк совпадает"
        else
            echo "  [WARN] Число строк различается"
            STATUS=1
        fi
    fi

    if [[ "$rows" == "0" ]]; then
				echo "  [WARN] Таблица пустая — проверка данных неполная"
				STATUS=1
		fi

done

echo ""
echo "Отчёт: $REPORT"

if [[ "$STATUS" -eq 0 ]]; then
    echo "[OK] Проверки завершены без расхождений"
else
    echo "[WARN] Обнаружены ошибки или расхождения"
fi

exit "$STATUS"
