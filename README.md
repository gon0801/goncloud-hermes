# Goncloud Hermes

Equipo local de ocho perfiles Hermes: un director, negocio y una cadena de ingenieria con verificacion independiente. Configuracion versionada; credenciales, memoria y tareas permanecen fuera de Git.

```text
Tu objetivo -> claw (director)
                 |-> operaciones <-> especialistas mediante consultas persistentes
                 `-> scout -> ingenieria -> implementer -> verifier
                          -> adversary -> reviewer -> claw (cierra y entrega)
```

Las pruebas y revisiones se eligen por la evidencia util que aportan al comportamiento o al riesgo del trabajo. Cada traspaso debe identificar el repositorio, revision y evidencia. Los perfiles son identidades de trabajo, no usuarios Windows aislados.

## Uso local

Desde este repositorio, usa la entrada local de orquestacion:

```powershell
$env:HERMES_HOME = Join-Path $env:LOCALAPPDATA 'hermes'
$python = Join-Path $env:HERMES_HOME 'hermes-agent\venv\Scripts\python.exe'
& $python scripts/run_local_workflow.py start --repository C:\dev\mi-proyecto --instruction-file C:\ruta\encargo.txt --max-steps 20 --json
```

El archivo contiene un encargo acotado y autorizado. No incluyas secretos en el encargo ni en sus fuentes: el contrato se conserva en el Kanban privado para reanudar. `status --workflow-id ID --json` consulta evidencia y `resume --workflow-id ID --json` continua el mismo workflow. `--stop-after scout` permite una inspeccion inicial.

El driver local crea la cadena durable y ejecuta cada rol mediante el router de suscripciones. La aprobacion del revisor se registra mediante `WorkflowService.review`; la entrega exige esa decision. El tablero nativo conserva dependencias, comentarios e intentos entre reinicios. Hermes y su selector nativo de modelos no eligen un coordinador alternativo para esta entrada.

## Enrutador de suscripciones

La tabla v9 del propietario (2026-10-29) lleva en cada carril un primario y 4 respaldos, y en una fila no se repite suscripcion (Claude, ChatGPT, Kimi, Grok, Z.AI, OpenCode Go). GLM solo aparece en codigo, operativo y simples; Kimi queda fuera de operativo y simples. El mapa agente -> carril cubre los 20 perfiles de Hermes, `default` incluido. Toda posicion se vincula por familia del modelo; los perfiles van con Anthropic por SU SUSCRIPCION de Claude (nunca API por token) y `opencode-go` solo sirve DeepSeek Flash (Fable fuera hasta confirmar plan). No queda ninguna ruta facturada por API. Los marcadores de la tabla son ejecutables: `(high)`, `(medium)`, `(low)` compilan a `agent.reasoning_overrides` y `(off)` significa sin parametro de razonamiento. Los fallos de autenticacion, cuota, modelo o timeout avanzan de posicion. Un limite de ritmo (`rate_limit`: "rate limit", "too many requests", "retry after", un 429 sin palabras de plan; en la salida del modelo solo cuenta la frase de error del proveedor) no es cuota: la misma posicion se reintenta hasta dos veces, tras 20 s y luego 60 s (o la espera que pida el proveedor, leida con su unidad, si no pasa de 120 s), con un tope de 180 s de espera por etapa; si sigue, avanza con la cuenta lista y fuera 2 minutos, o la espera pedida hasta 15. La cuota agotada ("usage limit", "quota", "insufficient balance", limite diario, semanal o mensual, o un freno que nombra el plan o su reinicio: "for your plan", "resets at", "billing period") avanza al instante y deja la cuenta 15 minutos fuera; si un mensaje trae palabras de los dos tipos, gana la cuota. Despues de una mutacion del workspace el siguiente intento recibe una continuacion con la revision y los archivos cambiados registrados, nunca una repeticion a ciegas. Las credenciales viven en los almacenes nativos de cada CLI o en el env privado `%LOCALAPPDATA%\hermes\subscription-router.env` (fuera de Git); los prompts viajan por stdin o archivo temporal privado y la salida de cada CLI se redacta y acota antes de convertirse en evidencia.

Las conversaciones de cada perfil usan proveedores Hermes nativos compilados de su propio carril (`anthropic`, `zai`, `kimi-coding`, `xai-oauth`, `opencode-go`), con llamadas a herramientas nativas; no hay un proveedor local que las escriba como texto. Como ninguna cadena de la v9 lleva `meta-ai`, la llave de `muse login` ya no se copia a ningun `.env` de perfil; en claw la llave de Meta sigue yendo al perfil `meta:manual` por stdin (`openclaw models auth paste-api-key --provider meta --agent main`) y reiniciando el gateway. Si el primario falla, el siguiente intento es el respaldo 1 del carril. Detalle en [docs/model-routing.md](docs/model-routing.md).

Aceptacion local 2026-09-14: 8/9 pruebas live aprobadas (Go, Zen, Muse, Claude Max, Kimi, Z.AI y Grok por suscripcion; DeepSeek por API). Solo Codex queda en cuarentena por `quota`, con fecha de reposicion declarada por el proveedor; avanza de slot y no bloquea ninguna etapa. En esta maquina el router necesita la variable de usuario `NODE_EXTRA_CA_CERTS` apuntando a la raiz TLS de Kaspersky (detalle en [docs/status.md](docs/status.md)); un proceso arrancado sin ella vera colgarse a Zen y fallar a Kimi. Scout `t_f2e2bb6d` aprobado sin cambios y la cadena completa `t_be290d83` fue **entregada**: siete etapas en orden, un intento cada una, revisor aprobado y el cambio autorizado acotado a un solo archivo.

La matriz vigente, la evidencia durable y los gates estan en [docs/model-routing.md](docs/model-routing.md) y [docs/status.md](docs/status.md). `configure_subscriptions.py --live-probe-all --only ADAPTADOR --json RUTA` verifica una cuenta y persiste su salud sanitizada. Un fallo deja cuarentena durable durante una hora; despues el router vuelve a intentar esa cuenta por si solo cuando un encargo llega a su posicion, y solo una inferencia real exitosa la levanta (un fallo repetido la vuelve a armar por otra hora). La cuota que se agota y se repone entra sola sin correr nada a mano. Ejecuta los probes uno por uno en el orden de la tabla.

## Instalacion reproducible

Windows: runtime instalado en `%LOCALAPPDATA%\hermes`, upstream en `hermes-agent`, perfiles en `profiles`. No se modifica upstream.

Despues de instalar ese commit con el instalador oficial de Windows, y despues de cada instalacion o actualizacion de Hermes, en una consola elevada:

```powershell
& "$env:LOCALAPPDATA\hermes\hermes-agent\venv\Scripts\python.exe" scripts/configure_team.py
```

Antes de cada despliegue corre el mismo comando con `--check`: valida los nueve perfiles contra este checkout y sale sin escribir nada; si reporta un conflicto, no hay despliegue hasta reconciliarlo.

El instalador de Hermes, al correr elevado, deja cada carpeta de `%LOCALAPPDATA%\hermes\tools\` (python, git, node, uv y las demas) con un ACL protegido que solo da acceso a SYSTEM, Administrators y OWNER RIGHTS. La tarea programada `Hermes_Gateway` corre con el token filtrado del usuario, donde Administrators no cuenta, asi que el usuario no puede ejecutar ese `python.exe` y el gateway nunca arranca tras un reinicio (2026-10-15). Por eso el configurador corre tambien despues de cada instalacion o actualizacion: revisa cada carpeta de `tools` con `icacls` y, si al usuario le falta lectura y ejecucion heredada a los hijos, se la concede por SID (`icacls <carpeta> /grant "*<SID>:(OI)(CI)RX" /T /C /Q`); las carpetas siguen sin ser escribibles por el usuario. Con `--check` solo las nombra y falla. Desde una sesion elevada todo parece funcionar, por eso el sintoma solo se ve en la tarea: ver [Hermes no contesta tras reiniciar](#hermes-no-contesta-tras-reiniciar).

Reaplicar es idempotente. El configurador retira solamente el `model`/`fallback_providers` que poseia, instala la fuente literal y el proveedor local en los nueve perfiles, y excluye Copilot. Conserva credenciales y opciones no administradas; ante conflictos se detiene para reconciliarlos. Guarda una copia `.goncloud-backup` antes del primer reemplazo. No borra perfiles.

Rollback: vuelve a una revision anterior del repo y reaplica `configure_team.py --allow-regression`; despues reinicia el gateway y abre una sesion nueva con `/new`. El proveedor que quede copiado pero ya no seleccionado es inerte. Para una recuperacion manual, conserva los archivos `.goncloud-backup` antes de tocar la configuracion.

## Respaldo y reinstalacion

`scripts/backup_hermes.py` respalda todo lo necesario para reinstalar Hermes en otra PC. Corre cada dia a las 03:00 como trabajo `no_agent` del director y deja `hermes-backup-YYYYMMDD.tar` en dos lugares: `%LOCALAPPDATA%\hermes-respaldo\` y gonserver `/mnt/data/backups/hermes/` (politica objetivo de 2 fechas confirmadas; la poda solo retira copias antiguas con evidencia independiente de cobertura). El tar va sin comprimir (desde el 2026-12-13): restic copia esa carpeta a OneDrive y B2, y sobre bytes sin comprimir solo guarda los trozos que cambiaron, mientras que un `.tar.gz` cambia entero cada dia y costaba una copia completa diaria. La poda local queda separada del ingreso y requiere evidencia independiente de los consumidores. Si todo sale bien no imprime nada y el cron no manda mensaje. Si algo falla imprime una sola linea `ERROR respaldo Hermes: ...`, sale con 1 y el cron la entrega por Telegram. Si la corrida no llega a imprimir nada (la PC apagada o el cron muerto), lo detecta gonserver: `vigila-respaldos` avisa si el ultimo tiene mas de 36 h o pesa menos de la mitad que el anterior.

Que entra. Todo el home `%LOCALAPPDATA%\hermes` (los perfiles, `config.yaml`, `.env`, `auth.json`, `subscription-router.env`, `kanban.db`, memorias, skills, crons, `backup-key`) menos lo que el instalador o el uso recrean: `hermes-agent`, `tools`, `installs`, `node`, `bin`, caches, `lsp`, logs, copias viejas (`backups`, `recovery-backups`, `state-snapshots`), los candados conocidos (`auth.lock` y los de la base del enrutador) y los pids. Tampoco entra el `.git` de `profiles\claw\plugins\jev`: su indice lo bloquea un proceso vivo y el plugin se reclona desde su remoto al reinstalar (paso 7 de "Reinstalar en una PC nueva"). Cada `profiles\<nombre>\` es un home completo y omite lo mismo. De `%USERPROFILE%` entra una lista cerrada: de cada CLI del enrutador (`.claude`, `.codex`, `.grok`, `.kimi`, `.kimi-code`, `.config\opencode`, `.local\share\opencode`) solo sus archivos sueltos de hasta 1 MB (login y ajustes, como `auth.json`, `config.toml`, `.credentials.json`, `settings.json`, `AGENTS.md`) y las carpetas que escribe el dueno (`skills`, `hooks`, `agents`, `rules`, `prompts`, `commands`, `memories`, `credentials` y parecidas); ademas `.claude.json`, `.claude\plugins\known_marketplaces.json`, `AppData\Roaming\himalaya`, `.gitconfig` y `.ssh`. Quedan fuera los paquetes, los plugins (se reinstalan desde la configuracion), caches, sesiones e historiales, temporales, logs, `*.log` y `*.bak*`. Un tope protege el tamano para que una cache nueva no infle el respaldo en silencio: un archivo del perfil de usuario de mas de 20 MB o un perfil de usuario que sume mas de 200 MB aborta la corrida con ERROR nombrando la ruta sin publicar ni subir. La solucion es agregar una regla. La tabla `RULES` del script es la lista completa con la razon de cada omision, y el `manifest.json` del archivo repite que se omitio y por que. Cada SQLite (reconocido por su encabezado, no por la extension) se copia con la API de backup en linea, asi que entra lo que todavia esta en el WAL, y la copia debe pasar `integrity_check` o el respaldo aborta sin subir nada. Un archivo o carpeta necesaria que no se pudo leer tambien termina en ERROR sin subir ni podar; solo los directorios temporales `owned-*` bajo `home/runtime/provider-plugins/` de la raiz global se omiten antes de listarlos. Solo se perdona lo que retiene un proceso vivo (sockets, `*.guard`, temporales, `.sqlite-maintenance.lock` y la salida de un cron escrita hace menos de 60 s), que el manifiesto anota como omitido. El login de Muse vive dentro de WSL y no entra.

El archivo lleva credenciales en claro: solo vive en la PC y en gonserver, nunca en Git ni en otro servidor.

La subida usa la llave existente `%LOCALAPPDATA%\hermes\backup-key` (`id_ed25519` y `known_hosts`) contra `clawbackup@10.13.13.1`, cuyo comando forzado recibe el archivo y devuelve su sha256; el script lo compara con el local y reintenta hasta 3 veces. Una subida fallida deja la copia local y la nombra en la linea de error. Hermes corta un script `no_agent` a los 3600 s, asi que el respaldo revisa el reloj antes de cada archivo que junta, escribe o sube y se detiene solo a los 3300 s (`--budget`) para que la linea de error llegue. Al empezar borra lo que dejo una corrida cortada a la mitad (`hermes-backup-*.tmp` y carpetas `.trabajo-*`). Si el archivo crece hasta no caber, sube `cron.script_timeout_seconds` y `--budget` juntos.

`configure_team.py` instala el script en `profiles\claw\scripts`. El cron diario reemplaza al semanal `respaldo-semanal-claw` (`backup-claw.sh`, que solo copiaba el perfil claw). Antes de crearlo, el receptor de gonserver debe aceptar la familia `hermes` con el nombre `.tar`: uno que solo acepte `claw-backup-*` rechaza la subida con "nombre invalido", y uno que valide el archivo con `gzip -t` la rechaza con "archivo corrupto o incompleto".

```powershell
hermes -p claw cron list                  # anota el id de respaldo-semanal-claw
hermes -p claw cron remove <id>
hermes -p claw cron create "0 3 * * *" --name respaldo-diario-hermes --script backup_hermes.py --no-agent --deliver telegram
hermes -p claw cron run <id-del-nuevo>    # primera corrida ahora; no debe llegar ningun ERROR
```

Cuando la primera corrida termine sin ERROR y el archivo aparezca en gonserver, puedes borrar `profiles\claw\scripts\backup-claw.sh` y `%LOCALAPPDATA%\hermes\scripts\backup-claw.sh`.

`scripts/limpieza_pc.py` borra cada domingo lo que se acumula solo en la PC: temporales y paquetes de npx viejos, instalaciones y navegadores viejos de Hermes y sus restos `.trash-*`/`.staging-*`. Nunca toca lo que nombra un proceso vivo ni lo que Hermes nombra en `state.db` (la instalacion activa) o en `tools\facts.json` (que herramienta usa cada instalacion). Igual que el respaldo, calla si sale bien y entrega una linea `ERROR` si algo falla:

```powershell
hermes -p claw cron create "30 5 * * 0" --name limpieza-semanal-pc --script limpieza_pc.py --no-agent --deliver telegram
```

### Laboratorio del transporte incremental H1

H1 conserva un tar completo por fecha en el receptor. `FULL` crea la primera base, `DELTA` exige que coincida su SHA-256 en ambos extremos y `QUERY` concilia un acuse sin transferir el tar. Un fallo no activa un envio completo; si el receptor confirma `ABSENT` para una operacion pendiente, el siguiente intento en el mismo modo reenvia exactamente el archivo congelado con su fecha y SHA originales (salvo que la fecha no publicada haya expirado con `ERR DATE`, caso en que se reporta `DATE` y se libera el pendiente para que avance el calendario). A partir de dos fechas confirmadas y en `RETURN_FULL`, la admision exige evidencia verificada de cada consumidor en `coverage_dir` (recibos o pines de fuente completa) y mantiene `HOLD` si falta cualquiera. La poda es separada del ingreso y exige recibos verificados de todos los consumidores (nunca pines). Los topes de `max_tar` y del codec (`codec_input_limit`, `codec_memory_mib`) se dimensionan de forma coherente en ambos extremos. El comando forzado no expone lectura, restauracion ni poda.

Con Python, PyYAML y zstd, ejecutar `python tests/backup_h1_lab.py --scratch <directorio-nuevo> --zstd <ruta-absoluta-a-zstd> [--size-mib 860]`. El directorio debe ser nuevo y desechable. La prueba genera datos sinteticos, pasa por el cliente y la entrada forzada, cuenta bytes del protocolo por tuberias locales y verifica los tars A, B y C contra SHA-256 e inventario, incluidas las filas SQLite. No mide una sesion SSH ni acredita cobertura real de los consumidores, durabilidad ante una caida del host o un corte operativo.

### Simulacro de restauracion

`scripts/restore_hermes_check.py` extrae un archivo en una carpeta temporal nueva y comprueba que coincide con su manifiesto (tamano y sha256 de cada archivo), corre `integrity_check` en cada SQLite, lee cada `config.yaml` y cada `.env` sin repetir sus valores, exige `home\.env`, `home\config.yaml`, `home\auth.json`, `home\kanban.db`, `home\backup-key\id_ed25519` y el `config.yaml` de cada perfil, falla si el respaldo anoto algun archivo sin leer, e imprime `OK restauracion de prueba ...: N perfiles, N crons, N bases, N archivos` o `ERROR ...` con salida 1. Nunca toca el home vivo y borra el temporal al terminar. El respaldo y el simulacro abren cada archivo con el prefijo `\\?\` de Windows, asi que una ruta de mas de 260 caracteres ya no falla; `--workdir` sigue disponible para elegir donde va el temporal.

```powershell
& $python scripts/restore_hermes_check.py C:\r\hermes-backup-20261015.tar
```

### Reinstalar en una PC nueva

`$python` es `"$env:LOCALAPPDATA\hermes\hermes-agent\venv\Scripts\python.exe"`.

1. Si la PC vieja sigue encendida, deten su gateway (`hermes -p claw gateway stop`) y deshabilita su tarea `Hermes_Gateway` (`schtasks /change /tn Hermes_Gateway /disable`). Dos gateways con el mismo token de Telegram se pelean el polling y los mensajes llegan a uno u otro al azar.
2. Instala Git for Windows, WSL y la VPN WireGuard a gonserver (`10.13.13.1`). Tailscale no sirve de respaldo: el nodo Tailscale de la PC esta desconectado. Si la PC tiene Kaspersky, exporta su raiz y fija `NODE_EXTRA_CA_CERTS` como dice [estado](docs/status.md) antes de arrancar cualquier proceso de Hermes.
3. Instala Hermes en el commit fijado (seccion "Instalacion reproducible") y clona este repo en `C:\dev\goncloud-hermes`. Deten el gateway que arranco el instalador: `hermes -p claw gateway stop`.
4. Trae el archivo mas nuevo de gonserver con tu cuenta de administrador (la cuenta `clawbackup` solo puede recibir):

   ```powershell
   mkdir C:\r
   scp <admin>@10.13.13.1:/mnt/data/backups/hermes/hermes-backup-YYYYMMDD.tar C:\r\
   ```

   Si la PC vieja sigue viva, sirve tambien su copia de `%LOCALAPPDATA%\hermes-respaldo\`.
5. Corre el simulacro sobre ese archivo. Si no imprime `OK`, prueba con el del dia anterior.
6. Con el gateway detenido, pon los archivos en su lugar y borra los `-wal` y `-shm` que dejo la instalacion nueva. El respaldo no trae ninguno (su contenido va dentro de la copia de cada base); uno que quede junto a una base restaurada se aplicaria sobre ella y la corromperia.

   ```powershell
   mkdir C:\r\x; tar -xf C:\r\hermes-backup-YYYYMMDD.tar -C C:\r\x
   robocopy C:\r\x\home "$env:LOCALAPPDATA\hermes" /E
   robocopy C:\r\x\user "$env:USERPROFILE" /E
   Get-ChildItem "$env:LOCALAPPDATA\hermes" -Recurse -File -Include *-wal,*-shm | Remove-Item
   ```

   `manifest.json` se queda fuera. Si el usuario de Windows ya no es `ehven`, busca rutas viejas: `Get-ChildItem "$env:LOCALAPPDATA\hermes" -Recurse -Include *.yaml,*.json | Select-String 'Users\\ehven'`.
7. Reinstala el plugin `jev`: el respaldo deja `profiles\claw\plugins\jev` sin su `.git` (ver "Que entra") y el configurador lo exige, asi que borra esa carpeta restaurada e instala el plugin con `hermes plugins` desde el repo de `director-plugins.json` en el commit fijado. Despues, en una consola elevada corre `& $python scripts/configure_team.py --check` y despues sin `--check`. Reescribe los scripts del director y `autoupdate.json` con las rutas de esta PC, y concede al usuario lectura y ejecucion sobre `%LOCALAPPDATA%\hermes\tools\`, que el instalador deja solo para administradores (seccion "Instalacion reproducible"); sin eso la tarea `Hermes_Gateway` del paso 8 reporta exito y no arranca nada.
8. Haz que el gateway arranque al iniciar sesion. En la PC vieja lo arranca la tarea programada `Hermes_Gateway`, configurada como "Interactive only" (corre solo con la sesion del usuario abierta). La PC nueva no la trae:
   - Si la PC vieja vive, exporta la tarea y creala igual: `schtasks /query /tn Hermes_Gateway /xml > C:\r\Hermes_Gateway.xml` en la vieja; `schtasks /create /tn Hermes_Gateway /xml C:\r\Hermes_Gateway.xml` en la nueva.
   - Si no, creala en el Programador de tareas con el nombre `Hermes_Gateway`, desencadenador "Al iniciar sesion" de tu usuario, "Ejecutar solo cuando el usuario haya iniciado sesion" y la accion que arranca el gateway del perfil `claw`. Revisa ademas la carpeta Startup del usuario: [estado](docs/status.md) registra una entrada de inicio ahi; deja una sola de las dos.
   - Si la PC vieja tenia `HERMES_HOME` como variable de usuario (`[Environment]::GetEnvironmentVariable('HERMES_HOME', 'User')`), fijala igual en la nueva: `[Environment]::SetEnvironmentVariable('HERMES_HOME', "$env:LOCALAPPDATA\hermes", 'User')`.
9. Rehaz los logins que fallen en el paso 11: los archivos de login copiados suelen bastar, pero un proveedor puede invalidar la sesion en una maquina nueva.
10. Vuelve a crear Muse en WSL: instala su CLI en Ubuntu e inicia sesion con el login oficial (ver [estado](docs/status.md)); su login no viaja en el respaldo.
11. Comprueba:
    - Cierra sesion y vuelve a entrar; `hermes -p claw gateway status` dice que el gateway esta corriendo.
    - Una sonda por adaptador de la fila `main`; cada una debe imprimir `"success": true, "marker_exact": true`:

      ```powershell
      $chain = (Get-Content model-routing.source.json | ConvertFrom-Json).chains.'dirigir-claw'
      for ($i = 0; $i -lt $chain.Count; $i++) { & $python scripts/probe_route.py --position $i $chain[$i] }
      ```

    - Un turno real del director: `hermes -p claw chat -q "Responde solo: PONG" --oneshot -Q` responde `PONG`.
    - `hermes -p claw cron list` muestra `respaldo-diario-hermes` y `vigia-modelos`.
    - En Telegram, `/new` en la sesion del director.

### Hermes no contesta tras reiniciar

Sintoma. Despues de reiniciar la PC la tarea `Hermes_Gateway` termina con exito (`schtasks /query /tn Hermes_Gateway /v`), pero `hermes -p claw gateway status` dice que no corre y `%LOCALAPPDATA%\hermes\logs\gateway-exit-diag.log` no registra ningun `gateway.start`. Desde una sesion elevada (ssh o consola de administrador) el gateway arranca a mano, lo que esconde la causa.

Revisa el ACL de las herramientas; si una carpeta solo lista SYSTEM, Administrators y OWNER RIGHTS, el token filtrado del usuario no puede ejecutarla:

```powershell
Get-ChildItem "$env:LOCALAPPDATA\hermes\tools" -Directory | % { icacls $_.FullName }
& $python scripts/configure_team.py --check     # falla nombrando cada carpeta de tools sin acceso
```

Arreglo. En una consola elevada, `& $python scripts/configure_team.py` sin `--check` concede lectura y ejecucion por SID a cada carpeta que falte. Despues `schtasks /run /tn Hermes_Gateway` y `hermes -p claw gateway status` debe decir que corre. Si `--check` pasa y aun no arranca, la causa es otra: revisa `%LOCALAPPDATA%\hermes\logs\gateway-exit-diag.log` y el historial de la tarea.

## Modelo y ejecucion continua

La seleccion de proveedor y las pruebas con inferencia real se registran en [estado](docs/status.md). Muse usa el login oficial de su CLI dentro de WSL; sus encargos conservan el sandbox de Muse y un archivo temporal privado, eliminado al terminar, mantiene el prompt fuera de la linea de comandos. No pegues claves en el chat ni en Git. No se copiaron tokens, canales, crons ni conexiones comerciales de OpenClaw.

Telegram: GO — gateway corriendo y aceptacion bidireccional aprobada con el workflow `t_4fe237e6` (ver [estado](docs/status.md)). Tras cada redespliegue del plugin, la sesion de Telegram debe renovarse con `/new`: una sesion restaurada conserva la lista de herramientas con la que nacio.

Telegram es solo transporte para el trabajo tecnico: el director recibe el mensaje, reparte la lectura a sus agentes y entrega todo lo que cambia algo al motor con la skill `motor`. El director conserva su terminal en Telegram por decision del propietario (Gmail, Calendario y Drive corren por la skill `google-workspace`, autorizada en el perfil `claw`; las demas cuentas de correo, por `himalaya` con su configuracion fuera de Git, ver [estado](docs/status.md)); ante un bloqueo su rol le exige reportar y parar. El despachador nativo del gateway es uno solo para todos los perfiles y lee el `config.yaml` raiz, donde esta encendido; `configure_team.py` le escribe ahi la lista blanca `kanban.dispatch_profiles` (los catorce especialistas de `team.json`) para que despache sus tarjetas y nunca una etapa de la cadena, que debe correr por el router. Cada perfil conversa por proveedores Hermes nativos compilados de su carril de la tabla v9; el router de suscripciones sigue siendo quien ejecuta las etapas de los workflows.

## Especialistas

Los catorce perfiles especialistas (`kanban.dispatch_profiles` en `team.json`) son del propietario: `configure_team.py` nunca los crea ni toca su `SOUL.md`, sus toolsets ni su workspace. Solo les administra dos cosas: la cadena nativa de modelos de su propio carril de la tabla v9 (cada perfil compila su fila), escrita como `model` + `fallback_providers` + `agent.reasoning_overrides`, y su copia del plugin con la tabla. Asi una tarjeta despachada a un especialista corre en una cadena conocida. Un perfil de la lista que no existe se omite con un aviso. Si el dueno cambio a mano `model`, `fallback_providers` o `agent.reasoning_overrides` (como el 2026-10-17), el despliegue rechaza con `user-managed model conflict` hasta que se corra con `--adoptar-ruteo-manual`, que acepta el vivo como previo y lo registra en `goncloud-managed.json` con fecha y motivo antes de aplicar la tabla.

## Plugins externos del director

claw declara dos plugins externos, fijados por commit en `director-plugins.json` (junto a `team.json`): `jev` ([hermes-jev-plugin](https://github.com/ajensenwaud/hermes-jev-plugin), tools `jev_evaluate/jev_check/jev_route/jev_score`, toolset `jev`) y `jev-skill-router-mcp` ([jev-skill-router](https://github.com/gon0801/jev-skill-router), MCP stdio por su propio `mcp.json` con `uv`, sin toolset). El manifiesto trae ademas una lista `local` — hoy `forja-queue-cap`, instalado a mano en el perfil del director (sube la cola ocupada del gateway de 32 a 128) y sin repo propio: el deploy solo lo deja habilitado y nunca copia, borra ni verifica sus archivos. En la config del director salen como `plugins.enabled: [goncloud-team, jev, jev-skill-router-mcp, forja-queue-cap]` y `platform_toolsets` (cli y telegram) con `jev` al final; ningun otro perfil recibe nada de esto. Ese es el estado vivo de la PC y el deploy lo lee como reconciliado, sin conflicto.

Aparte de esos tools, el propio codigo de goncloud-team consulta a JEV sin pasar por el modelo: `plugins/goncloud-team/jev_cliente.py` re-clasifica las fallas del router de suscripciones y de `muse_bridge`, y el ticker de raices distingue transporte caido de resultado invalido. En una decisión sí/no, JEV manda «sí» con p ≥ `jev_umbral` (0.85 en el `config_schema` de `plugin.yaml`, con interruptor por punto) y «no» con p ≤ 1 − umbral; en una clasificación (choice, como `reclasificar_falla`) manda solo con p ≥ umbral; la zona intermedia, sin respuesta o con el punto apagado deja la regla actual (la heuristica que ya habia). Cada consulta queda en `<home de Hermes>/jev/decisiones.jsonl`, sin credenciales ni texto crudo. La config efectiva del plugin viaja al driver desacoplado serializada en su entorno (`GONCLOUD_JEV_*`), que es donde el hijo la resuelve. JEV clasifica fallas; nunca decide lo reservado a David (permisos, dinero, merges, aprobaciones).

`configure_team.py` nunca clona ni instala plugins: se instalan a mano con `hermes plugins` en el commit fijado del manifiesto. Su trabajo es conciliarlos. En `--check` verifica por plugin que el directorio exista, que `git rev-parse HEAD` sea el sha fijado, que los unicos cambios con seguimiento sean archivos del parche (los untracked como `.hermes-catalog.json`, `.venv` o `__pycache__` se toleran) y que cada archivo parchado tenga su sha256. Un archivo pristino se reporta como `Parche por aplicar`; sin `--check` lo parchea con `git apply` desde `patches/claw/<plugin>/` y re-verifica. Cualquier otro contenido, otro sha o un cambio ajeno con seguimiento es un conflicto con su motivo; un plugin ausente falla con la instruccion de instalarlo con `hermes plugins` en el sha del manifiesto, sin instalarlo nunca por su cuenta. En un home sin perfil claw, el deploy declara los plugins en la config y avisa la instalacion sin fallar (los de la lista `local`, sin repo, se instalan aparte a mano); el `--check` siguiente sigue rojo hasta instalarlos.

Cada plugin del director lleva sus parches locales: `jev` lleva `patches/claw/jev/0001-secret-scope.patch` sobre `client.py` (en el gateway multiplexado el `.env` del perfil no llega a `os.environ` y la llave se resuelve con `agent.secret_scope.get_secret`, 2026-10-18) y el skill router no lleva parches: el fork `gon0801/jev-skill-router` fijado por commit ya trae el `model` en `call_adapter`, el `_skills_root()` y el filtro allow/deny (`patches` vacio, asi que un `mcp_server.py` con seguimiento sucio en el plugin instalado falla `configure_team --check`). Los parches de un mismo archivo forman una cadena en lista ordenada y el apply corre en orden hasta el ultimo: el manifiesto guarda el sha256 de cada eslabon (el parchado de uno es el pristino del siguiente) y del estado final, calculados clonando el repo publico al sha y aplicando los parches con git en bytes LF; un estado intermedio se reporta como `Parche por aplicar` y un apply lo deja en el final. Para subir de version un plugin: nuevo sha y nuevos sha256 en el manifiesto (mismo procedimiento) y las pruebas de `tests/test_director_plugins.py`, que fijan cada literal, se actualizan en el mismo commit. Las suites que despliegan homes desechables para otros rasgos apuntan `GONCLOUD_DIRECTOR_PLUGINS` a un manifiesto de prueba, igual que `GONCLOUD_MUSE_LOGIN` aparta el deploy de la llave del dueno.

## Claw sigue la misma tabla

Las cadenas de claw (OpenClaw, Mac Mini) se derivan de los carriles de `model-routing.source.json`. `claw-routing.json` dice que carril corre cada agente de claw, y `scripts/claw_models.py` deriva lo que claw deberia tener y lo compara con una foto de lo vivo; nunca escribe en claw.

```bash
python3 scripts/claw_models.py desired
python3 scripts/claw_models.py check --live ../goncloud-openclaw/docs/patches/modelos-vivos-2026-10-12.json5
```

`check` sale con 1 y lista cada diferencia (agente, posicion o thinking). La foto se toma en el host del gateway con un parse de solo lectura de `openclaw.json`; su formato esta en el encabezado del archivo.

Dos vigias sin IA revisan las maquinas y dejan su aviso en la cola del motor de la Mac, que lo manda a Telegram por Server Alerts. Se agregaron porque el 2026-10-18 claw volvio al orden de antes de la v6 y nadie se entero en cuatro dias.

**Que revisa cada uno.**

- `scripts/vigila_modelos.py` corre en la Mac cada dia a las 08:00 (`ai.goncloud.vigila-modelos`). Lee la tabla, la config real de claw (Mini) y de los 23 perfiles de Hermes (PC) por ssh, y compara por agente la cadena ordenada de modelo y esfuerzo, el modelo por omision de claw, el modelo propio de cada cron (`tareas-programadas.json`) y la vision del director. Si algo difiere o una maquina no contesta, avisa; el detalle queda en `~/Library/Logs/goncloud/vigila-modelos.log`.
- `scripts/vigila_tareas.py --maquina mac|mini|pc` corre en cada maquina cada 30 minutos y lee solo lo suyo: los LaunchAgents (Mac y Mini), los crons de claw y su memoria (Mini) y los crons de Hermes (PC). Avisa cuando una tarea no corre, su ultima corrida fallo o avisa un fallo y queda como buena, y senala las que usan otro modelo, caen en la ventana de reinicio de claw o pesan de mas. La politica vive en `tareas-programadas.json`. Lo que encuentra tambien queda en `~/Library/Logs/goncloud-vigia.log` (Mac y Mini) o `%LOCALAPPDATA%\goncloud-vigia\vigia.log` (PC).

**Donde viven.** Cada maquina corre su propia copia fija y no el checkout: `~/goncloud-vigia` en la Mac y la Mini, `%LOCALAPPDATA%\goncloud-vigia` en la PC. Trae `scripts/`, `tareas-programadas.json`, `model-routing.source.json`, `claw-routing.json` y `team.json`; el que corre en la Mac lee las tablas de ahi (`--raiz`) y encola en `~/goncloud-vigia/avisos`, un enlace a la cola del motor. En la PC corre `GoncloudVigia` (tarea programada) con el Python del runtime de Hermes. En la Mac y la Mini, `ai.goncloud.vigila-tareas` (`StartInterval` 1800). Lo ya avisado vive fuera de la copia, así que `instala_vigias` y el rollback no lo borran: `~/.local/state/goncloud-vigia/estado.json` en la Mac y la Mini, `%LOCALAPPDATA%\goncloud-vigia-estado\estado.json` en la PC. Las tareas apagadas a propósito se anotan en `apagadas_a_proposito` de `tareas-programadas.json` (nombre → motivo) y no avisan `NO_CORRE`.

**A mano.** `--seco` imprime los hallazgos y no encola nada. Sale 0 sin hallazgos urgentes, 1 con alguno y 2 si no pudo leer su politica o las tablas.

```bash
python3 ~/goncloud-vigia/scripts/vigila_tareas.py --maquina mac --raiz ~/goncloud-vigia --seco
python3 ~/goncloud-vigia/scripts/vigila_modelos.py --raiz ~/goncloud-vigia --seco
```

**Instalar y quitar.** Desde la Mac, con el repo al dia:

```bash
MOTOR_SHA=<sha> scripts/instala_vigias.sh   # sin MOTOR_SHA usa origin/HEAD
scripts/instala_vigias_checklist.sh         # --comprueba: 0 solo si las tres maquinas estan bien
scripts/instala_vigias_rollback.sh          # quita los vigias nuevos y pone lo .anterior
```

`instala_vigias.sh` baja los archivos con `git archive` del commit, arma la copia en `goncloud-vigia.nuevo`, corre cada vigia una vez con `--seco` (la salida queda en `~/Library/Logs/goncloud/instala-vigias.log`) y solo entonces la cambia por `mv`, dejando la anterior como `goncloud-vigia.anterior`. Si el `--seco` truena en una maquina, esa no se toca y las demas siguen. El plist viejo de `vigila-modelos` queda como `.plist.anterior`. `--comprueba` revisa en las tres maquinas que exista la copia, que el vigia este cargado, que ningun plist o tarea apunte a `~/dev` ni a `~/.motor` y que un `--seco` salga 0 o 1.

## Cambiar un modelo

Un modelo entra a la tabla despues de probarse con una llamada real, nunca antes. Una version nueva de un modelo en uso la cambia el vigia solo (ver abajo); a mano queda pasar a otro modelo.

1. `python3 scripts/promote_model.py <viejo> <nuevo>` muestra las celdas que cambiarian y las sondas que hay que correr; no escribe nada.
2. En la PC, con el Python del runtime Hermes, cada sonda debe imprimir `"success": true, "marker_exact": true`: `python scripts/probe_route.py --position 3 "meta/muse-wonder-1.0 (high)"`. La sonda llama al adaptador directo, fuera del router, asi que un fallo no pone a nadie en cuarentena. Si la celda esta en la fila `main`, el director la usa por su proveedor nativo y esa ruta se prueba aparte.
3. `python3 scripts/promote_model.py <viejo> <nuevo> --apply` escribe la tabla. Con `--hold-claw` claw se queda en el modelo viejo (queda anotado en `id_overrides` de `claw-routing.json`); `--release-claw <nuevo>` lo suelta cuando claw ya pueda servirlo.
4. Haz commit de la tabla y despliega con `configure_team.py --check` y luego sin `--check`. Las pruebas que nombran modelos leen `tests/fixtures/model-routing.source.json`, no la tabla viva.
5. Para claw: `claw_models.py check` contra una foto fresca dice que falta; el parche se aplica en el host del gateway en un hueco sin corridas.

## Vigia de modelos

`scripts/model_watch.py` corre una vez al dia como trabajo programado sin agente del director (`cron`, `no_agent`). Lee los catalogos publicos (models.dev y la lista de OpenCode Go), avisa de lo que cambio desde la corrida anterior (un modelo nuevo de una familia que la tabla usa, un modelo en uso que desaparecio de su ruta, el CLI de Muse atrasado, una fuente que lleva tres corridas sin poder leerse) y cambia solo a la version nueva de un modelo en uso.

Una version nueva es otro id de la misma linea con numero mayor: `grok-4.7` -> `grok-4.8`, `gpt-5.6-sol` -> `gpt-6.1-sol`, `claude-opus-5-5` -> `claude-opus-6`, `k3` -> `k4`. La familia Kimi es `k` seguida de un numero (`k3`, `k4`, `k3-256k`) y `kimi-`; el router y el vigia comparten esas familias. No cuentan las fotos con fecha (`claude-opus-5-5-20260922`), los ids sin version (`kimi-for-coding`), los marcados `preview`, `exp`, `alpha`, `beta`, `free` o `latest`, ni los `deprecated`. Una etiqueta en las posiciones 0 y 1 sigue la lista de OpenCode Go; en 2 o mas, el catalogo de su proveedor. Una etiqueta en las dos a la vez no se cambia sola y se avisa.

Por cada cambio, en el checkout de la PC (`hermes_autoupdate.py`):

1. Corre todas las sondas reales de la etiqueta nueva (`probe_route.py`). Si una falla, no escribe nada y avisa por que.
2. Corre el mismo turno `PONG` del paso 3 sobre la cadena de hoy. Si ya falla (por ejemplo, OpenCode Go caido), el cambio queda pendiente sin escribir nada: la comprobacion de despues no podria distinguir el modelo nuevo.
3. Escribe la tabla, hace commit `auto(modelos): viejo -> nuevo` (solo ese archivo; si la tabla tiene cambios sin commit no toca nada), despliega con `configure_team.py` y comprueba `configure_team.py --check` y un turno real del director que debe responder `PONG`.
4. Si la comprobacion falla, `git revert` y vuelve a desplegar. Si pasa, `git pull --no-rebase` y `git push`; un push fallido se avisa y el cambio se queda.

El mensaje dice que se cambio, que se probo y fallo (con la falla de la sonda), y nada mas. Un aviso de falla se repite solo cuando su texto cambia, asi que un modelo que espera cuota avisa una vez. Un cambio revertido no se reintenta solo: su aviso termina en "No lo vuelvo a intentar hasta que lo revises." y queda en el estado bajo la clave `revertido:viejo -> nuevo`. Para que lo vuelva a intentar, borra esa clave (en `model_watch.state.json`, dentro de `autoupdate`). Si sale otra version mas nueva, ese par es otro y si se intenta. Sin novedades no imprime nada y el trabajo queda en silencio. `--dry-run` no guarda nada ni cambia ningun modelo.

`configure_team.py` instala en `profiles\claw\scripts` el vigia, `model_lines.py`, `hermes_autoupdate.py`, `promote_model.py` y `autoupdate.json` (ruta del checkout, el Python con que se desplego, `hermes.cmd` y `git`). Sin `autoupdate.json` el vigia solo avisa. Su estado vive junto al script, en `model_watch.state.json`.

Hermes corta un script `no_agent` a los 3600 s de reloj (`HERMES_CRON_SCRIPT_TIMEOUT` o `cron.script_timeout_seconds`; `HERMES_CRON_TIMEOUT` es la inactividad de los trabajos con agente y no aplica). Un cambio empieza solo si su peor caso cabe; si no, queda pendiente para el dia siguiente. El vigia no reinicia el gateway; como en cualquier despliegue, la sesion de Telegram del director toma su cadena nueva con `/new`.

```powershell
hermes -p claw cron create "35 8 * * *" --name vigia-modelos --script model_watch.py --no-agent --deliver telegram
```

### Claw

En la Mini con OpenClaw 2026.11 o posterior usa `--managed-hot-reload` en los argumentos del LaunchAgent. Con este modo el actualizador le pide a `config.get` solo la revisión y el gateway valida y aplica `config.patch` con ese `baseHash`. La config la lee de su archivo, igual que el modo con suspensión: el `sourceConfig` de la respuesta es una vista redactada de la config resuelta y en 2026.12 no trae `modelPolicy`, ni el `agentRuntime` ni el `params.thinking` de cada modelo, ni las filas de un proveedor propio (medido en la Mini el 2026-12-13). La configuración de modelos se recarga en caliente. Las sondas de Codex usan un agente con esa ruta y comprueban el identificador del modelo que respondió. La ejecución con suspensión descrita abajo corresponde a versiones anteriores.


Claw no lee este repo, asi que se actualiza solo en la Mac Mini con `scripts/claw_autoupdate.py` y `scripts/model_lines.py`, sobre su config viva. Por cada ref de una cadena con version nueva agrega la ref nueva sin quitar nada (fila del proveedor propio, `modelPolicy.allow`, `agents.defaults.models`), la prueba con una llamada real (`openclaw infer model run`; anthropic con un turno real por `claude-cli`) con el thinking que usan las cadenas, renombra cada uso y comprueba un turno real con la ref nueva y que la vieja ya no aparezca en la config. Si la sonda o la comprobacion fallan, deshace solo lo suyo sobre una lectura nueva de la config (un parche que vencio el tiempo pudo haber entrado): la ref nueva vuelve a ser la vieja donde el renombre la puso y se quita lo que agrego, y lo que otro escritor cambio mientras tanto se queda. Los ajustes por modelo de la ref nueva (`agents.defaults.models` y `agents.entries.*.models`) se quitan aunque otro escritor los haya editado: despues de restaurar nada nombra la ref nueva. La fila del proveedor para la ref nueva es del runner y se cambia por la vieja aunque otro escritor la haya editado; el aviso lo dice ("la fila <id> tenia cambios ajenos y se quito"). Si otro escritor apunto a la ref nueva otra cosa (una cadena, la allowlist), restaura la config entera de antes. Si en un mismo arreglo no puede separar su cambio del ajeno (por ejemplo, la allowlist ya tenia las dos refs), restaura la config entera de antes y el aviso lo dice. La config viva se lee de su archivo (`--config`, por defecto `~/.openclaw/openclaw.json`) y no con `gateway call config.get`, que sale con 1 mientras el runner tiene la ventana abierta; un archivo a medio escribir se vuelve a leer, y su contenido nunca va a un aviso porque guarda secretos. Cada parche lleva `--replace-path` para todo arreglo que pierde un elemento, y un parche vacio no se manda: la CLI rechaza los dos casos.

`config patch` mata las corridas en vuelo, asi que cada escritura (agregar, renombrar, restaurar) corre dentro de una ventana exclusiva que el gateway concede solo cuando no hay corridas: `openclaw gateway suspend --wait 0 --json`. Si esta ocupado contesta `busy` (o `draining`, o `conflict` si otro tiene la ventana) sin retener nada, y el runner vuelve a preguntar cada 5 minutos (`WINDOW_POLL`) hasta 40 minutos (`EXCLUSIVE_WAIT`); sin ventana el cambio queda pendiente y no se escribe nada. Los cambios que faltan en esa corrida quedan pendientes al instante, sin pedir ventana ("el gateway siguio ocupado; queda para la siguiente corrida"): cada uno esperaria otros 40 minutos y tres cambios llevarian la corrida de las 04:50 a las 07:00. Una sonda o una comprobacion fallida no detiene los cambios siguientes. El runner ignora el `retryAfterMs` que sugiere el gateway (20 s): cada pregunta, aunque conteste `busy`, cierra la admision del gateway entre 13 y 20 s y en ese lapso rechaza trabajo nuevo; preguntar cada 20 s lo dejaria rechazando trabajo casi todo el tiempo. Por eso corre de noche y pregunta poco. Cada pregunta lleva `--timeout 30000` (con los 10 s de la CLI el gateway no alcanzaba a contestar) y un `--request-id` fijo para toda la ventana (`claw-autoupdate-<uuid>`). Una pregunta sin respuesta (vencio el tiempo o salio sin JSON) pudo haber recibido la ventana igual, asi que se repite una vez al instante con el mismo id: el gateway devuelve la ventana que ya dio a ese id en vez de dar otra. Ninguna respuesta es fatal: lo que no es `ready` es "todavia no". Si una ventana se concedio pero su id nunca llego, el gateway la suelta solo a los 2 minutos. Mientras la ventana esta abierta el gateway rechaza trabajo nuevo, incluidos los mensajes del propietario, por eso dura solo los segundos del parche y se libera siempre con `openclaw gateway resume <id>`, tambien si algo falla; si el runner muere, la ventana vence sola. Nunca se usa `--wait` mayor que 0, que rechazaria trabajo nuevo durante toda la espera. Las sondas y el turno de comprobacion corren fuera de la ventana, porque necesitan que el gateway acepte trabajo. Una restauracion espera ventana hasta 10 minutos (`RESTORE_WAIT`) y despues restaura igual, y el aviso lo dice. Si queda pendiente despues de agregar la ref nueva, la siguiente corrida sigue desde ahi. `shutdownBudget.activeWork` no sirve como senal de reposo: no cuenta las corridas embebidas y se queda con conteos viejos.

Corre a las 04:50 desde launchd y no desde un cron de OpenClaw: un trabajo de cron cuenta como trabajo del gateway, y entonces la ventana nunca estaria lista. A esa hora el propietario duerme y es lo mas probable que no haya corridas; de dia una corrida de agente dura 20 minutos o mas y puede no haber ningun hueco. El runner manda su propio aviso con `openclaw message send --channel telegram`, solo cuando hay algo nuevo, al chat de `--to` (por defecto el del propietario). Sus avisos usan la misma regla de una sola vez, incluido el par en espera tras una restauracion despues del renombre, y viven en `claw_autoupdate.state.json` (clave `notices`) junto al script. Si Telegram no toma el aviso, el estado no se guarda y la siguiente corrida lo repite (un par revertido se vuelve a intentar una vez en ese caso). Lo que imprime queda en `~/Library/Logs/goncloud/claw-autoupdate.log`.

Instalacion en la Mini (una vez). Copia `scripts/claw_autoupdate.py`, `scripts/model_lines.py` y `scripts/ai.goncloud.claw-autoupdate.plist` a `~/goncloud-autoupdate/` (la Mini no tiene este repo; por ejemplo `scp` desde la Mac) y despues, en la Mini:

```bash
mkdir -p ~/Library/Logs/goncloud ~/Library/LaunchAgents
python3 ~/goncloud-autoupdate/claw_autoupdate.py --openclaw "$(command -v openclaw)" --dry-run
sed -e "s|__PYTHON3__|$(command -v python3)|" \
    -e "s|__SCRIPT__|$HOME/goncloud-autoupdate/claw_autoupdate.py|" \
    -e "s|__OPENCLAW__|$(command -v openclaw)|" \
    -e "s|__PATH__|$(dirname "$(command -v node)"):/usr/bin:/bin:/usr/sbin:/sbin|" \
    -e "s|__HOME__|$HOME|g" \
    ~/goncloud-autoupdate/ai.goncloud.claw-autoupdate.plist \
    > ~/Library/LaunchAgents/ai.goncloud.claw-autoupdate.plist
plutil -lint ~/Library/LaunchAgents/ai.goncloud.claw-autoupdate.plist
launchctl bootstrap gui/$(id -u) ~/Library/LaunchAgents/ai.goncloud.claw-autoupdate.plist
```

`--dry-run` lista lo que cambiaria y no toca nada. launchd no expande `~` ni `$HOME`, por eso el `sed` escribe rutas completas; `__PATH__` lleva el directorio de `node` porque `openclaw` arranca con `#!/usr/bin/env node`. Para correrlo ya: `launchctl kickstart gui/$(id -u)/ai.goncloud.claw-autoupdate`. Para quitarlo: `launchctl bootout gui/$(id -u)/ai.goncloud.claw-autoupdate`. Si quedo instalado el cron `autoactualiza-modelos` de OpenClaw de la version anterior, borralo (`openclaw cron list` lo muestra).

## Modelos escritos a mano fuera de la tabla

Lanzadores, agentes de cada CLI y scripts fijan modelos que la tabla no gobierna. `pinned-files.json` lista esos archivos (hoy, los de la Mac del propietario) y `scripts/pinned_models.py` los revisa: dice que modelo fija cada uno, en que linea, y si sigue en los catalogos publicos (`ok`, `deprecated`, `not in the catalogs`). Un modelo Kimi se reconoce como en el router: `k` y un numero, con o sin contexto (`k3`, `k4`, `kimi/k4`, `k3-256k`); `k8s`, `4k` o `k10s` no cuentan. Con `--write` guarda la lista en `scripts/pinned-models.json`, que el instalador entrega junto al vigia; asi el vigia tambien avisa cuando uno de esos modelos desaparece. No cambia ningun archivo ajeno.

```bash
python3 scripts/pinned_models.py            # reporte
python3 scripts/pinned_models.py --write    # reporte y lista para el vigia; despues, desplegar
```

## Calidad

El remoto es `github.com/gon0801/goncloud-hermes`; la CI (`sistema-agentes.yml`) corre la bateria `test_sistema_agentes_*` UNA vez por bloque: el PR vive en draft hasta el APROBADO y al pasar a ready corre la bateria sobre el SHA final (en draft no corre nada); el push a `feat/hermes-team` reusa el veredicto si el arbol es identico al de la cabeza del PR (`.github/scripts/reusar_completa.sh`), y nada de `gh workflow run` en el flujo normal. Ademas compara el espejo de G byte a byte contra el commit fijado. Durante el desarrollo se ejecuta localmente solamente el archivo de pruebas cambiado, y al cierre la bateria completa.

Gate y despliegue 2026-09-27: 414 tests aprobados y 3 skips de plataforma; 8/8 hooks; `git diff --check` limpio. La regresion y una inferencia controlada prueban que `main` avanza OpenCode Go -> Claude Opus 5 `xhigh` sin tocar Kimi. Los nueve perfiles y el reinicio del gateway estan documentados en [estado](docs/status.md).

```powershell
& "$env:LOCALAPPDATA\hermes\hermes-agent\venv\Scripts\python.exe" -m unittest discover -s tests -v
python -m pre_commit run --all-files
```

Candados: higiene, JSON/YAML, lint y formato Python. Nunca usar `--no-verify`. El plugin usa la base Kanban nativa en directorios temporales para las pruebas; no crea trabajos reales ni llama modelos en los tests.

En esta computadora, pre-commit esta instalado en `C:\Python314\python.exe`; se puede usar ese ejecutable en lugar de `python`. La bateria usa el Python del runtime Hermes, que contiene las dependencias nativas del tablero.

## Contrato compartido con G

`shared/sistema-agentes/g/` es una copia en espejo de parte de `gon0801/goncloud-openclaw` (G): los modulos `scripts/sistema_agentes/contrato.py`, `derivar.py` y `__init__.py`, todos los fixtures de `scripts/tests/fixtures/sistema-agentes/` y `docs/evidence/agent-work/politica-calidad.json`, con las mismas rutas que en G. `shared/sistema-agentes/pin.json` fija el commit de G y el sha256 de cada archivo copiado. La copia es byte-exacta: nada del espejo se edita a mano y los hooks de pre-commit no la reformatean.

La prueba `tests/test_sistema_agentes_pin.py` recalcula los digests y exige que el espejo no traiga ni un archivo de mas ni de menos. La CI (`.github/workflows/sistema-agentes.yml`) baja cada archivo del pin desde `raw.githubusercontent.com` en el commit fijado (`scripts/verificar_pin_g.py`) y lo compara byte a byte, ademas de correr `python3 -m unittest discover -s tests -p "test_sistema_agentes_*.py"`.

Para actualizar la copia (por ejemplo, cuando G mueve el contrato): un solo PR que cambia `pin.json` y los archivos juntos, sin ediciones de por medio.

## Alcance de autonomia

Resolver detalles tecnicos y consultar entre roles entra en una orden autorizada. Gastos, mensajes externos, secretos, borrados amplios o despliegues fuera del alcance requieren tu decision. La politica y el plugin no son una sandbox: un proceso con tus permisos Windows puede usar terminal y acceder a tus archivos. No se promete inmunidad a instrucciones maliciosas ni correccion matematica de una revision por IA.

Fuentes comerciales heredadas: packing usa MercadoLibre y Amazon Seller Central/Flex, no Odoo. Toda regla nueva debe conservar origen y fecha; no se importo informacion comercial viva.
