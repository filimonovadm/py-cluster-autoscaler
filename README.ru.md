# py-cluster-autoscaler

[Short version in English](README.md)

[![CI](https://github.com/filimonovadm/py-cluster-autoscaler/actions/workflows/ci.yml/badge.svg)](https://github.com/filimonovadm/py-cluster-autoscaler/actions/workflows/ci.yml)

Cluster autoscaler для Kubernetes на Python. Добавляет ноды, когда подам не хватает места, и безопасно убирает лишние, когда нагрузка падает. Ноды создаёт через [k3d](https://k3d.io), поэтому весь цикл масштабирования можно запустить на своём компьютере, без облака и расходов.

![Демо: 12 подов ждут места, autoscaler добавляет две ноды, а после снижения нагрузки удаляет их](docs/demo.gif)

Это запись [examples/demo.sh](examples/demo.sh) на настоящем кластере k3d. Весь цикл занял около полутора минут, паузы в записи сокращены.

## Что реализовано

- **Безопасное удаление нод.** Cordon, повторная проверка на свежих данных, eviction с учётом PodDisruptionBudget. При ошибке до удаления ноды всё откатывается, а drain, прерванный падением процесса, обрабатывает следующий запуск.
- **Расчёт по requests.** Число нод определяет упаковка подов по CPU, памяти и лимиту подов (first-fit decreasing) с учётом DaemonSet. Ноды, которые ещё создаются, тоже учитываются, чтобы не создавать лишних.
- **Защита чужих нод.** Удаляются только управляемые ноды: проверяются кластер, роль, имя и метка. Есть лимиты, паузы и dry-run.
- **Минимальные права.** Контейнер работает не от root, с файловой системой только для чтения и без capabilities. В ClusterRole только нужные операции с нодами и подами. Docker socket, нужный для k3d, по умолчанию выключен.
- **GitOps и CI.** Helm-чарт, Argo CD, GitHub Actions с линтерами, тестами, сборкой и сканированием образа.
- **Наблюдаемость.** Метрики Prometheus по нодам, подам, операциям и ошибкам.
- **Тесты.** 200 unit-тестов и интеграционные сценарии на настоящих кластерах k3d.

Логика масштабирования отделена от инфраструктуры интерфейсом `NodeProvider`: для другой платформы достаточно реализовать этот интерфейс и подключить его при старте, алгоритм менять не придётся.

## Архитектура

```mermaid
flowchart LR
    subgraph app["py-cluster-autoscaler"]
        loop["Цикл<br/>autoscaler.py"]
        plan["Расчёты без побочных эффектов<br/>planning.py"]
        drain["Drain<br/>drain.py"]
        kube["Клиент Kubernetes<br/>kube.py"]
        provider["Интерфейс NodeProvider<br/>k3d.py"]
        metrics["/metrics"]
    end
    api["Kubernetes API"]
    k3d["k3d CLI"]
    docker["Docker"]
    prom["Prometheus"]

    loop --> plan
    loop --> drain --> kube
    loop --> kube -->|"ноды, поды,<br/>cordon, eviction"| api
    loop --> provider -->|"список, создание,<br/>удаление"| k3d --> docker
    docker -.->|"новая нода<br/>входит в кластер"| api
    loop --> metrics
    prom -.-> metrics
```

Один поток раз в `loop_interval` секунд читает состояние кластера и принимает решение. Своей базы нет: возраст ноды берётся у провайдера, пометка о незаконченном drain хранится в аннотации ноды.

| Модуль | Что делает |
|---|---|
| `model.py` | Поды и ноды: только поля, нужные для решений; расчёт effective request |
| `planning.py` | Чистые функции: сколько нод добавить, можно ли убрать ноду |
| `autoscaler.py` | Порядок действий, лимиты, паузы, восстановление после сбоев |
| `drain.py` | Eviction с повторами и таймаутом |
| `interfaces.py` | Интерфейсы провайдера и Kubernetes API |
| `k3d.py`, `kube.py` | Их реализации |

Нода считается управляемой, только если у неё есть метка `py-cluster-autoscaler/managed=true` **и** контейнер этого кластера k3d с именем вида `k3d-<cluster>-<pool>-<id>-0`. Остальные ноды autoscaler не трогает.

## Как добавляются ноды

1. Берутся поды в `Pending`, которые планировщик пометил как `Unschedulable`.
2. Поды с неподдерживаемыми правилами и поды крупнее пустой ноды пропускаются. Они видны в логе и в метрике `pca_ignored_pods`.
3. Остальные сортируются по убыванию и раскладываются по принципу first-fit: сначала на свободное место, затем на ноды, которые уже создаются, и только потом на новые. Учитываются CPU, память и число подов.
4. Число новых нод ограничивается `max_nodes` и `scale_up_cooldown`.

Размер новой ноды — это минимум из `node_template` и реальных allocatable уже работающих управляемых нод, минус по одному поду каждого DaemonSet.

Если нод меньше `min_nodes`, недостающие создаются без ожидания паузы. Исключение — предыдущее создание закончилось ошибкой.

Контейнер, который за `provisioning_timeout` так и не стал нодой Kubernetes, удаляется.

## Как удаляются ноды

За один цикл убирается не больше одной ноды. Условия:

- requests её подов ниже `utilization_threshold` (по CPU и по памяти) не меньше `unneeded_time` подряд;
- все её поды вместе помещаются на других нодах;
- нет подов, которым помогла бы новая нода, и нод, которые ещё создаются;
- прошёл `scale_down_cooldown`, нод больше `min_nodes`.

Ноду не удалить, пока на ней есть под без контроллера, под с `emptyDir` или `hostPath`, под с неподдерживаемыми правилами, системный под из `kube-system` (кроме DaemonSet) или сам autoscaler.

Порядок удаления:

1. Cordon и аннотация одним запросом.
2. Повторная проверка всех условий на свежих данных.
3. Eviction через `policy/v1`. PodDisruptionBudget соблюдается: отказ 429 повторяется с растущей паузой до `drain_timeout`.
4. Удаление контейнера и проверка, что он действительно исчез.
5. Удаление объекта `Node`.

Если что-то пошло не так до удаления контейнера, нода возвращается в работу. Если процесс упал посреди drain, это сделает следующий запуск. Ноды, которые закрыл человек, autoscaler не открывает (исключение — в разделе «Ограничения»).

## Быстрый старт

Нужны Docker, [uv](https://docs.astral.sh/uv/), k3d 5.9, kubectl и Helm (для второго режима). Команды запускаются из корня репозитория. Они создают отдельный кластер `pca-demo` со своим kubeconfig и не меняют `~/.kube/config`.

Ноды k3d видят ресурсы всего Docker-хоста, поэтому в примере их размер ограничен числом подов: 8 на сервере и 5 на каждой новой ноде.

### Режим 1: процесс на хосте (рекомендуется)

```bash
make setup
mkdir -p .tmp
export KUBECONFIG="$PWD/.tmp/pca-demo.kubeconfig"

k3d cluster create pca-demo --servers 1 --agents 0 --no-lb \
  --kubeconfig-update-default=false --kubeconfig-switch-context=false \
  --k3s-arg '--disable=traefik,servicelb,metrics-server@server:*' \
  --k3s-arg '--kubelet-arg=max-pods=8@server:*'
k3d kubeconfig get pca-demo > "$KUBECONFIG"
kubectl -n kube-system wait --for=create deployment/coredns --timeout=60s
kubectl -n kube-system rollout status deployment/coredns

kubectl create deployment load --image=registry.k8s.io/pause:3.10 --replicas=12
sleep 5  # планировщик успеет пометить лишние поды как Unschedulable

# Посмотреть решение, ничего не меняя
uv run py-cluster-autoscaler --config examples/config.yaml --kubeconfig "$KUBECONFIG" --dry-run --once

# Запустить по-настоящему, остановка по Ctrl+C
uv run py-cluster-autoscaler --config examples/config.yaml --kubeconfig "$KUBECONFIG"
```

В другом терминале (с тем же `KUBECONFIG`) видно, как появляются ноды, а после уменьшения нагрузки исчезают:

```bash
kubectl get nodes --watch
kubectl scale deployment load --replicas=1
curl -s localhost:8080/metrics | grep ^pca_
```

То же самое одной командой, как в записи выше: `./examples/demo.sh`. Перед запуском остановите autoscaler и удалите `load`.

Удалить кластер:

```bash
KUBECONFIG="$PWD/.tmp/pca-demo.kubeconfig" k3d cluster delete pca-demo
```

`KUBECONFIG` здесь обязателен: без него k3d перезапишет `~/.kube/config`.

### Режим 2: Helm внутри кластера

> **Осторожно.** Для k3d поду нужен Docker socket, а это права root на хосте. Режим годится только для локальной демонстрации. По умолчанию socket выключен, и чарт без него не установится. Провайдеру облачных нод socket был бы не нужен.

Кластер создаётся с socket внутри сервера, туда же загружается образ:

```bash
mkdir -p .tmp
export KUBECONFIG="$PWD/.tmp/pca-demo.kubeconfig"

k3d cluster create pca-demo --servers 1 --agents 0 --no-lb \
  --kubeconfig-update-default=false --kubeconfig-switch-context=false \
  --k3s-arg '--disable=traefik,servicelb,metrics-server@server:*' \
  --k3s-arg '--kubelet-arg=max-pods=8@server:*' \
  --volume /var/run/docker.sock:/var/run/docker.sock@server:0
k3d kubeconfig get pca-demo > "$KUBECONFIG"

make image
k3d image import --cluster pca-demo py-cluster-autoscaler:dev
helm install py-cluster-autoscaler charts/py-cluster-autoscaler \
  --namespace autoscaler --create-namespace \
  --values charts/py-cluster-autoscaler/values-k3d-demo.yaml --wait

kubectl create deployment load --image=registry.k8s.io/pause:3.10 --replicas=12
kubectl -n autoscaler logs deploy/py-cluster-autoscaler -f
```

На Linux добавьте `--set dockerSocket.groupId=$(stat -c %g /var/run/docker.sock)`. Значение по умолчанию `0` подходит для Docker Desktop.

Контейнер работает не от root, с файловой системой только для чтения и без capabilities. ClusterRole разрешает только `get/list/patch/delete` для нод, `get/list` для подов и `create` для `pods/eviction`.

### Режим 2 через Argo CD

[deploy/argocd/application.yaml](deploy/argocd/application.yaml) ставит тот же чарт прямо из этого репозитория. Подготовка как в режиме 2, до `helm install`, с двумя отличиями: вместо Helm в кластер ставится Argo CD, а лимит подов на сервере нужен больше, например `max-pods=12`, иначе Argo CD займёт все места.

```bash
kubectl create namespace argocd
kubectl apply --server-side -n argocd \
  -f https://raw.githubusercontent.com/argoproj/argo-cd/v3.6.7/manifests/core-install.yaml
kubectl apply -f - <<EOF
apiVersion: argoproj.io/v1alpha1
kind: AppProject
metadata: {name: default, namespace: argocd}
spec:
  sourceRepos: ["*"]
  destinations: [{namespace: "*", server: "*"}]
  clusterResourceWhitelist: [{group: "*", kind: "*"}]
EOF
kubectl apply -f deploy/argocd/application.yaml
kubectl -n argocd get application py-cluster-autoscaler --watch
```

`core-install.yaml` — минимальная установка без веб-интерфейса. Проект `default` обычно создаёт argocd-server, которого здесь нет, поэтому он создаётся вручную.

## Конфигурация

Один YAML-файл, пример — [examples/config.yaml](examples/config.yaml). В Helm те же ключи лежат в `config`, но часть значений по умолчанию задаёт `values.yaml`. Неизвестный ключ или неверное значение — ошибка при старте. Время указывается в секундах.

| Ключ | По умолчанию | Значение |
|---|---|---|
| `max_nodes` | обязателен | Максимум управляемых нод. Сервер и ноды, созданные вместе с кластером, не считаются |
| `node_template` | обязателен | `cpu`, `memory`, `pods` — allocatable новой ноды |
| `k3d.cluster` | обязателен | Имя кластера k3d |
| `k3d.pool` | `pca` | Часть имени создаваемых нод |
| `k3d.k3s_args` | `[]` | Аргументы k3s для новых нод |
| `k3d.command_timeout` | `120` | Таймаут одной команды k3d |
| `provider` | `k3d` | Другие провайдеры не реализованы |
| `min_nodes` | `0` | Минимум управляемых нод |
| `loop_interval` | `10` | Пауза между циклами |
| `scale_up_cooldown` | `30` | Пауза после добавления нод |
| `scale_down_cooldown` | `300` | Пауза перед удалением: после старта, добавления, удаления или неудачного drain |
| `unneeded_time` | `300` | Сколько нода должна быть недогружена |
| `utilization_threshold` | `0.5` | Порог загрузки по requests, от 0 до 1 |
| `provisioning_timeout` | `180` | Сколько ждать, пока новая нода войдёт в кластер |
| `drain_timeout` | `120` | Сколько ждать освобождения ноды |
| `metrics_port` | `8080` | Порт метрик |
| `dry_run` | `false` | Только писать решения в лог |

Флаги: `--config` (обязателен), `--kubeconfig`, `--dry-run`, `--once`. Без `--kubeconfig` используются только учётные данные пода. `KUBECONFIG` и `~/.kube/config` намеренно не читаются, чтобы случайно не изменить чужой кластер. При старте autoscaler также проверяет, что kubeconfig и `k3d.cluster` указывают на один кластер.

С `--once` ноды не удаляются, если `scale_down_cooldown` или `unneeded_time` больше нуля: таймеры начинаются заново при каждом запуске.

## Метрики

| Метрика | Что показывает |
|---|---|
| `pca_managed_nodes`, `pca_upcoming_nodes` | Управляемые ноды и те из них, что ещё входят в кластер |
| `pca_min_nodes`, `pca_max_nodes` | Лимиты из конфигурации |
| `pca_candidate_pods` | Поды, которые планировщик не смог разместить |
| `pca_ignored_pods{reason}` | Поды, которым новая нода не поможет |
| `pca_scale_up_total{result}`, `pca_scale_down_total{result}` | Операции с результатом `success` или `failed` |
| `pca_loop_errors_total`, `pca_loop_duration_seconds` | Ошибки и длительность цикла |
| `pca_last_successful_loop_timestamp_seconds` | Время последнего цикла без ошибок |

## Тесты

```bash
make lint                   # ruff и mypy
make test-unit              # логика, чарт, манифесты; нужен helm, кластер не нужен
make helm-lint
make actionlint
make image scan             # сборка и Trivy
make test-integration-host  # процесс на хосте и настоящий k3d
make test-integration-helm  # образ, чарт и autoscaler внутри k3d
```

Интеграционные тесты создают кластер `pca-it-<случайный суффикс>` и удаляют только его.

- `test-integration-host`: dry-run ничего не меняет; создаётся ровно рассчитанное число нод; PDB останавливает drain, и нода возвращается в работу; после смягчения PDB нода удаляется; `min_nodes` соблюдается; сервер не затронут.
- `test-integration-helm`: проверка прав через `kubectl auth can-i` и добавление ноды из пода.

`make scan` останавливается на уязвимостях HIGH и CRITICAL, для которых есть исправление. Бинарник k3d проверяется отдельно и сборку не останавливает: в версии 5.9.0 такие уязвимости есть, а исправить их можно только в самом k3d.

## Что проверено, а что нет

- Локально всё запускалось на macOS (arm64) с Docker Desktop, k3d 5.9.0 и k3s 1.36. На Linux (amd64) в CI проходят линтеры и unit-тесты, собирается и сканируется образ. Сам autoscaler с k3d там не запускался.
- Только unit-тестами, без живого кластера, проверены:
  - упаковка по CPU и памяти (ноды k3d показывают ресурсы всего хоста, поэтому на кластере ограничивалось число подов);
  - ошибки создания и ноды, которые так и не вошли в кластер;
  - восстановление после падения посреди drain;
  - неудачное или неподтверждённое удаление контейнера и очистка оставшихся объектов `Node`;
  - ошибки Kubernetes API и k3d во время drain.
- Удаление нод из пода проверено на живом кластере вручную. Автоматический тест есть только для режима процесса на хосте.
- Интеграционные тесты в GitHub Actions не входят, они запускаются только локально.
- Argo CD проверен вручную на локальном k3d (v3.6.7, `core-install`): синхронизация из GitHub, self-heal после ручного изменения Deployment, добавление и удаление нод. Полная установка из `install.yaml` не проверялась.

## Ограничения

**Область применения.** Сейчас есть только провайдер k3d, облачные ноды не поддерживаются. Для production в облаке подойдут Cluster Autoscaler или Karpenter.

**Неподдерживаемые поды.** Autoscaler не добавляет ради них ноды, а нода, на которой такой под уже работает, не удаляется. Это поды, у которых есть:

- `nodeSelector` или обязательная node affinity;
- обязательная pod affinity или anti-affinity;
- topology spread с `DoNotSchedule`;
- `hostPort`;
- PVC или generic ephemeral volume;
- `resourceClaims`, ресурсы на уровне пода, запрос любых ресурсов кроме CPU и памяти;
- свой `schedulerName`.

Мягкие (preferred) правила и tolerations не учитываются. Ноды с taint `NoSchedule` или `NoExecute` не считаются свободным местом. Зон, нескольких групп нод и приоритетов подов нет.

**Упрощённая модель планировщика.**

- Под может помещаться по расчёту, но оставаться в `Pending` по другой причине, например из-за обязательной anti-affinity у уже работающих подов. Тогда нода не добавляется, а удаление нод останавливается, пока такой под не запустится или не будет удалён.
- По той же причине перенесённый при drain под может не встать на выбранную ноду. Он вернётся в `Pending` и будет обработан как обычный.
- Размер новой ноды задан вручную в `node_template`. Если он больше реального, первая нода может оказаться меньше расчётной; дальше берётся реальный размер.

**Один экземпляр.** Leader election нет, поэтому запускать две копии нельзя.

**Таймеры в памяти.** После перезапуска отсчёт до удаления нод начинается заново.

**Простые probes.** Они проверяют только ответ `/metrics`, поэтому зависший цикл виден лишь по метрике `pca_last_successful_loop_timestamp_seconds`.

**Одновременный cordon.** Если закрыть ноду вручную в тот же момент, когда её закрывает autoscaler, или во время drain, он не отличит ваш cordon от своего. При откате нода снова откроется, и cordon придётся повторить.

**Нет ремонта нод.** Нода, которая вошла в кластер и потом стала `NotReady`, не заменяется, но учитывается в `max_nodes`.

**Особенности k3d.**

- Все ноды — контейнеры на одном хосте. Реальных ресурсов от новой ноды не прибавляется.
- Доступ к Docker socket равен правам root на хосте.
- На Linux нужно указать группу socket в `dockerSocket.groupId`.
- k3d создаёт ноду копированием существующей. Если socket подключён к серверу, он окажется и во всех новых нодах.
- Агент, добавленный вручную, может унаследовать метку `py-cluster-autoscaler/managed`. Обычно autoscaler его не трогает, потому что имя не подходит под шаблон. Но агент с меткой и именем вида `k3d-<cluster>-<pool>-<id>-0`, где `<id>` — любые строчные латинские буквы и цифры, считается управляемым и может быть удалён.

## Лицензия

[MIT](LICENSE)
