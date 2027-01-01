# Recuperar la rotación local H1
El verificador instalado fuera de git pierde las comillas de la ruta al pasar por sh y encadena try después de punto y coma. Sustituir solo la invocación con un parche versionado y comprobable. Usar runuser con argumentos separados, sin shell, con la misma cuenta restringida. Registrar el resultado y propagar fallos técnicos al verificador. Mantener la política de los dos últimos días confirmados por familia y la autoridad de retiro existente. El servicio de respaldo puede terminar con éxito aunque falle el paso auxiliar.

| Frontera y unidad | Respuesta y prueba |
| --- | --- |
| OneDrive y B2 por familia y fecha, para que una copia no cubra otra | Comprobar recibos de restauración y hash de ambos destinos antes de operar. Ante timeout, 429 o 5xx reintentar en la próxima ejecución. Ante 401, 403, vacío o incompleto detener la retirada afectada sin marcar pérdidas. Probar falta de cobertura. |
| Lectura del diario y configuración por familia | Si falla o falta el receptor, detener sin borrado manual. Probar error del proceso y ruta con espacios. |
| Escritura por copia | Solo receiver.ingress.prune usa bloqueo, validación y estados persistentes. Probar retención y recuperación tras interrupción con las pruebas del receptor. Si hay trabajo pendiente respetar HOLD. |
| Reinicio, medianoche o cambio de destino | Releer fechas confirmadas en cada ejecución. Probar main con dos invocaciones y verificar que la segunda no retira nada. |
| Instalación por servidor | Validar el original, compilar, guardar reversión y sustituir atómicamente. Ejecutar hermes-h1-coverage main en producción y verificar recuentos, integridad de las dos últimas y espacio. Ante error restaurar el ejecutable y conservar las copias. |

Si hay exactamente dos COMMITTED, ejecutar también prune para resolver RETIRING. Con menos de dos conservar todo. Probar interrupción tras marcar RETIRING, reejecutar hermes-h1-coverage.main con el receptor de laboratorio, comprobar RETIRED y aceptar el siguiente respaldo. Omitir poda ante fallo de verificación.
