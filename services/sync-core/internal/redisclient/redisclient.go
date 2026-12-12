// Package redisclient construye el cliente Redis de sync-core a partir de la
// configuración, eligiendo entre una sola instancia y el modo Sentinel.
//
// El modo Sentinel (R3, patrón Cluster) no cambia nada aguas abajo: el store
// y el bus ya dependen de redis.UniversalClient, interfaz que satisfacen
// tanto el cliente de una instancia como el de conmutación por error. Así la
// alta disponibilidad del primario queda aislada en este único punto.
package redisclient

import (
	"errors"
	"fmt"
	"time"

	"github.com/redis/go-redis/v9"

	"github.com/HanamDavid/tint-monorepo/services/sync-core/internal/config"
)

// ErrSentinelSinNombre indica que se dieron Sentinels pero no el nombre del
// primario: sin él el cliente no sabría qué primario pedir.
var ErrSentinelSinNombre = errors.New("REDIS_MASTER_NAME es obligatorio en modo Sentinel")

// Build arma el cliente Redis. Si hay Sentinels configurados devuelve un
// cliente de conmutación por error que descubre el primario; si no,
// interpreta REDIS_URL y devuelve un cliente de una sola instancia. No abre
// conexiones: el arranque sondea con Ping por separado.
func Build(cfg config.Config) (*redis.Client, error) {
	if len(cfg.RedisSentinelAddrs) > 0 {
		if cfg.RedisMasterName == "" {
			return nil, ErrSentinelSinNombre
		}
		fo := &redis.FailoverOptions{
			MasterName:    cfg.RedisMasterName,
			SentinelAddrs: cfg.RedisSentinelAddrs,
			// Afinamiento de conmutación (R3, ADR 0037): tras promover Sentinel, el
			// pool se reconstruye y un comando contra el primario caído no debe
			// costar los 5 s del DialTimeout por defecto. Con un marcado corto y
			// reintentos acotados, cada intento fallido se resuelve rápido y se
			// reintenta contra el primario nuevo, acortando el hueco de servicio.
			// No afecta la operación normal: fuera de un fallo de conexión no se
			// redial ni se reintenta en el camino caliente.
			DialTimeout:     500 * time.Millisecond,
			MaxRetries:      3,
			MinRetryBackoff: 20 * time.Millisecond,
			MaxRetryBackoff: 200 * time.Millisecond,
		}
		// Las credenciales y la base de datos se reutilizan desde REDIS_URL
		// si está presente (los Sentinels solo resuelven la dirección del
		// primario). Sin REDIS_URL, el cliente usa los valores por defecto.
		if cfg.RedisURL != "" {
			opt, err := redis.ParseURL(cfg.RedisURL)
			if err != nil {
				return nil, fmt.Errorf("REDIS_URL: %w", err)
			}
			fo.Username = opt.Username
			fo.Password = opt.Password
			fo.DB = opt.DB
		}
		return redis.NewFailoverClient(fo), nil
	}
	opt, err := redis.ParseURL(cfg.RedisURL)
	if err != nil {
		return nil, fmt.Errorf("REDIS_URL: %w", err)
	}
	return redis.NewClient(opt), nil
}
