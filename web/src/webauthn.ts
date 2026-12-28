type Descriptor = Omit<PublicKeyCredentialDescriptor, 'id'> & { id: string }
export type RegistrationOptions = Omit<PublicKeyCredentialCreationOptions, 'challenge' | 'user' | 'excludeCredentials'> & {
  challenge: string
  user: PublicKeyCredentialUserEntityJSON
  excludeCredentials?: Descriptor[]
  hints?: string[]
}
export type AssertionOptions = Omit<PublicKeyCredentialRequestOptions, 'challenge' | 'allowCredentials'> & {
  challenge: string
  allowCredentials?: Descriptor[]
}
interface CredentialJSON<T> {
  type: 'public-key'
  id: string
  rawId: string
  authenticatorAttachment: string | null
  clientExtensionResults: AuthenticationExtensionsClientOutputs
  response: T & { clientDataJSON: string }
}
export type RegistrationJSON = CredentialJSON<{ attestationObject: string; transports: string[] }>
export type AssertionJSON = CredentialJSON<{
  authenticatorData: string
  signature: string
  userHandle: string | null
}>

export function toBase64url(input: ArrayBuffer | Uint8Array): string {
  const bytes = input instanceof Uint8Array ? input : new Uint8Array(input)
  let binary = ''
  for (const byte of bytes) binary += String.fromCharCode(byte)
  return btoa(binary).replace(/\+/g, '-').replace(/\//g, '_').replace(/=+$/, '')
}

export function fromBase64url(value: string): Uint8Array<ArrayBuffer> {
  if (!/^[A-Za-z0-9_-]*$/.test(value) || value.length % 4 === 1) {
    throw new TypeError('Invalid base64url')
  }
  const binary = atob(value.replace(/-/g, '+').replace(/_/g, '/'))
  return Uint8Array.from(binary, char => char.charCodeAt(0))
}

function descriptor(item: Descriptor): PublicKeyCredentialDescriptor {
  return { ...item, id: fromBase64url(item.id) }
}

export function creationOptions(options: RegistrationOptions): PublicKeyCredentialCreationOptions {
  return {
    ...options,
    challenge: fromBase64url(options.challenge),
    user: { ...options.user, id: fromBase64url(options.user.id) },
    excludeCredentials: options.excludeCredentials?.map(descriptor),
  }
}

export function requestOptions(options: AssertionOptions): PublicKeyCredentialRequestOptions {
  return {
    ...options,
    challenge: fromBase64url(options.challenge),
    allowCredentials: options.allowCredentials?.map(descriptor),
  }
}

export async function windowsHelloAvailable(): Promise<boolean> {
  if (!globalThis.isSecureContext || typeof PublicKeyCredential === 'undefined') return false
  try {
    return await PublicKeyCredential.isUserVerifyingPlatformAuthenticatorAvailable()
  } catch {
    return false
  }
}

function identity(key: PublicKeyCredential) {
  return {
    type: 'public-key' as const,
    id: key.id,
    rawId: toBase64url(key.rawId),
    authenticatorAttachment: key.authenticatorAttachment,
    clientExtensionResults: key.getClientExtensionResults(),
  }
}

export async function registerWindowsHello(options: RegistrationOptions, signal?: AbortSignal): Promise<RegistrationJSON> {
  const key = await navigator.credentials.create({ publicKey: creationOptions(options), signal })
  if (!(key instanceof PublicKeyCredential) || !(key.response instanceof AuthenticatorAttestationResponse)) {
    throw new Error('No Windows Hello registration returned')
  }
  const response = key.response
  return {
    ...identity(key),
    response: {
      clientDataJSON: toBase64url(response.clientDataJSON),
      attestationObject: toBase64url(response.attestationObject),
      transports: response.getTransports?.() ?? [],
    },
  }
}

export async function authenticateWindowsHello(options: AssertionOptions, signal?: AbortSignal): Promise<AssertionJSON> {
  const key = await navigator.credentials.get({ publicKey: requestOptions(options), signal })
  if (!(key instanceof PublicKeyCredential) || !(key.response instanceof AuthenticatorAssertionResponse)) {
    throw new Error('No Windows Hello assertion returned')
  }
  const response = key.response
  return {
    ...identity(key),
    response: {
      clientDataJSON: toBase64url(response.clientDataJSON),
      authenticatorData: toBase64url(response.authenticatorData),
      signature: toBase64url(response.signature),
      userHandle: response.userHandle ? toBase64url(response.userHandle) : null,
    },
  }
}
