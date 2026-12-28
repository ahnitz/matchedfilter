#ifndef AP_THREADSTORE_H
#define AP_THREADSTORE_H
/* One zeroed instance of a struct per thread, made when the thread first asks for it and
   released when the thread exits. AP_THREAD_STORE(type, name, release) defines

     type *name_peek(void)   the calling thread's instance, or NULL before name_get made it
     type *name_get(void)    the same, made if need be (NULL when it cannot be allocated)

   release(type *) frees what an instance holds, not the instance. Where threads have no exit
   hook (Windows) the instance is static storage and what it holds at exit is not freed. */
#include <stdlib.h>

#if defined(__unix__) || defined(__APPLE__)
#include <pthread.h>
#define AP_THREAD_STORE(type, name, release)                                                  \
  static pthread_once_t name##_once = PTHREAD_ONCE_INIT;                                      \
  static pthread_key_t name##_key;                                                            \
  static void name##_exit(void *v){ if(v){ release((type *)v); free(v); } }                   \
  static void name##_init(void){ pthread_key_create(&name##_key, name##_exit); }              \
  static type *name##_peek(void){                                                             \
    pthread_once(&name##_once, name##_init);                                                  \
    return (type *)pthread_getspecific(name##_key);                                           \
  }                                                                                           \
  static type *name##_get(void){                                                              \
    type *s = name##_peek();                                                                  \
    if(!s){                                                                                   \
      s = (type *)calloc(1, sizeof(*s));                                                      \
      if(s && pthread_setspecific(name##_key, s)!=0){ free(s); return NULL; }                 \
    }                                                                                         \
    return s;                                                                                 \
  }
#else
#if defined(_MSC_VER)
#define AP_THREAD_LOCAL __declspec(thread)
#else
#define AP_THREAD_LOCAL _Thread_local
#endif
#define AP_THREAD_STORE(type, name, release)                                                  \
  AP_THREAD_LOCAL static type name##_static;                                                  \
  static type *name##_peek(void){ return &name##_static; }                                    \
  static type *name##_get(void){ return &name##_static; }
#endif
#endif
